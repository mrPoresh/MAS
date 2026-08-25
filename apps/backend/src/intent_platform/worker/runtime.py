from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, TextIO, cast

from intent_platform.application.turn_worker import (
    TurnAssemblyRepository,
    TurnAssemblyTickDisposition,
    TurnAssemblyWorker,
)
from intent_platform.observability import (
    FlowRecorder,
    LoggingSettings,
    OtlpHttpExporterSettings,
    OtlpHttpFlowExporter,
    configure_flow_logging,
    get_flow_recorder,
    new_trace,
    set_flow_recorder,
)
from intent_platform.storage.mongo_ingress import MongoIngressRepository

from .settings import WorkerSettings

Clock = Callable[[], datetime]
Sleeper = Callable[[float], None]


class _SharedMongoClient(Protocol):
    def __getitem__(self, name: str) -> object: ...

    def close(self) -> None: ...


class TickDisposition(Protocol):
    @property
    def value(self) -> str: ...


class WorkerTick(Protocol):
    """The shape every worker tick shares: a tenant and a named disposition."""

    @property
    def tenant_id(self) -> str: ...

    @property
    def disposition(self) -> TickDisposition: ...


class TurnProcessor(Protocol):
    def process_once(self, now: datetime) -> WorkerTick: ...


class RepositoryFactory(Protocol):
    def __call__(
        self,
        database: object,
        *,
        client: object,
        tenant_id: str,
    ) -> TurnAssemblyRepository: ...


class ProcessorFactory(Protocol):
    def __call__(
        self,
        repository: TurnAssemblyRepository,
        *,
        worker_id: str,
        lease_duration: timedelta,
        retry_delay: timedelta,
    ) -> TurnProcessor: ...


MongoClientFactory = Callable[..., _SharedMongoClient]
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_PROCESSOR_STAGES = {
    "TurnAssemblyWorker": "assemble",
    "RunLaunchWorker": "launch",
    "ActionOutboxWorker": "execute",
}


def _processor_stage(processor: TurnProcessor) -> str:
    """Return a bounded, low-cardinality name for the configured tick."""

    return _PROCESSOR_STAGES.get(type(processor).__name__, "process")


class WorkerRuntime:
    """Own the outer polling loop and one shared provider client."""

    def __init__(
        self,
        *,
        settings: WorkerSettings,
        client: _SharedMongoClient,
        processors: tuple[tuple[str, TurnProcessor], ...],
        clock: Clock,
        sleeper: Sleeper,
        logger: logging.Logger,
        flow_recorder: FlowRecorder | None = None,
    ) -> None:
        # A tenant may own several ticks (assembly, run launch, dispatch), but no
        # tick may exist outside the allowlist and no allowlisted tenant may be
        # silently unserved.
        served = tuple(tenant_id for tenant_id, _ in processors)
        if any(tenant_id not in settings.worker_tenants for tenant_id in served):
            raise ValueError("worker processors must stay inside the tenant allowlist")
        if set(served) != set(settings.worker_tenants):
            raise ValueError("every allowlisted tenant requires a worker processor")
        self._settings = settings
        self._client = client
        self._processors = processors
        self._clock = clock
        self._sleeper = sleeper
        self._logger = logger
        self._flow_recorder = flow_recorder
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def process_cycle(self) -> tuple[WorkerTick, ...]:
        if self._closed:
            raise RuntimeError("worker runtime is closed")
        observed_at = self._clock()
        outcomes: list[WorkerTick] = []
        for tenant_id, processor in self._processors:
            tick_started = time.monotonic()
            outcome = processor.process_once(observed_at)
            if outcome.tenant_id != tenant_id:
                raise RuntimeError("worker outcome crossed its configured tenant scope")
            outcomes.append(outcome)
            log_tick = (
                self._logger.debug
                if outcome.disposition.value == TurnAssemblyTickDisposition.IDLE.value
                else self._logger.info
            )
            log_tick(
                "worker_tick tenant=%s disposition=%s",
                tenant_id,
                outcome.disposition.value,
            )
            if self._flow_recorder is not None:
                processor_stage = _processor_stage(processor)
                self._flow_recorder.emit(
                    event=f"worker.{processor_stage}.tick.finished",
                    stage=processor_stage,
                    status=outcome.disposition.value,
                    trace=new_trace(),
                    tenant_id=tenant_id,
                    worker_id=self._settings.worker_id,
                    processor=processor_stage,
                    duration_ms=(time.monotonic() - tick_started) * 1_000,
                    attempt=getattr(outcome, "attempt_count", None),
                    conversation_id=getattr(outcome, "conversation_id", None),
                    turn_id=getattr(outcome, "turn_id", None),
                    run_id=getattr(outcome, "run_id", None),
                    command_id=getattr(outcome, "command_id", None),
                )
        return tuple(outcomes)

    def run(self, *, once: bool) -> int:
        # The action path is a separate set of ticks, so a worker with it off
        # still assembles turns and looks healthy while producing no runs at all.
        # Startup is the one place that can say so before anyone goes looking.
        self._logger.info(
            "worker_start worker_id=%s tenants=%d processors=%d action_path=%s mode=%s",
            self._settings.worker_id,
            len(self._settings.worker_tenants),
            len(self._processors),
            "on" if self._settings.worker_action_path_enabled else "off",
            "once" if once else "continuous",
        )
        if self._flow_recorder is not None:
            self._flow_recorder.emit(
                event="worker.started",
                stage="process",
                status="started",
                trace=new_trace(),
                worker_id=self._settings.worker_id,
            )
        try:
            if once:
                self.process_cycle()
                return 0
            while True:
                self.process_cycle()
                self._sleeper(self._settings.worker_poll_seconds)
        except KeyboardInterrupt:
            self._logger.info("worker_shutdown_requested")
            return 0
        except Exception as exc:
            # Provider exception messages may contain connection details, so the
            # message is dropped - but the class name is ours, carries no
            # payload, and is the difference between a diagnosable failure and a
            # silent one.
            self._logger.error(
                "worker_cycle_failed error=%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            raise RuntimeError("worker cycle failed") from None
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._client.close()
        except Exception:
            self._logger.error("worker_client_close_failed")


def create_worker_runtime(
    *,
    settings: WorkerSettings | None = None,
    mongo_client_factory: MongoClientFactory | None = None,
    repository_factory: RepositoryFactory | None = None,
    processor_factory: ProcessorFactory | None = None,
    clock: Clock = lambda: datetime.now(UTC),
    sleeper: Sleeper = time.sleep,
    logger: logging.Logger | None = None,
    flow_recorder: FlowRecorder | None = None,
) -> WorkerRuntime:
    active_settings = settings or WorkerSettings()
    active_logger = logger or logging.getLogger("intent_platform.worker")
    active_flow_recorder = flow_recorder or get_flow_recorder()
    client_factory = mongo_client_factory or _load_mongo_client_factory()
    build_repository = repository_factory or _build_mongo_repository
    build_processor = processor_factory or _build_processor
    client: _SharedMongoClient | None = None
    try:
        client = client_factory(
            active_settings.mongo_uri.get_secret_value(),
            tz_aware=True,
        )
        database = client[active_settings.mongo_database]
        processors: list[tuple[str, TurnProcessor]] = []
        for tenant_id in active_settings.worker_tenants:
            repository = build_repository(
                database,
                client=client,
                tenant_id=tenant_id,
            )
            if repository.tenant_id != tenant_id:
                raise ValueError("worker repository crossed its configured tenant scope")
            processor = build_processor(
                repository,
                worker_id=active_settings.worker_id,
                lease_duration=timedelta(seconds=active_settings.worker_lease_seconds),
                retry_delay=timedelta(seconds=active_settings.worker_retry_seconds),
            )
            processors.append((tenant_id, processor))
            if active_settings.worker_action_path_enabled:
                processors.extend(
                    _build_action_path_processors(
                        settings=active_settings,
                        database=database,
                        client=client,
                        tenant_id=tenant_id,
                        clock=clock,
                    )
                )
        return WorkerRuntime(
            settings=active_settings,
            client=client,
            processors=tuple(processors),
            clock=clock,
            sleeper=sleeper,
            logger=active_logger,
            flow_recorder=active_flow_recorder,
        )
    except Exception:
        if client is not None:
            try:
                client.close()
            except Exception:
                active_logger.error("worker_client_close_failed")
        raise RuntimeError("worker runtime initialization failed") from None


def _build_action_path_processors(
    *,
    settings: WorkerSettings,
    database: object,
    client: _SharedMongoClient,
    tenant_id: str,
    clock: Clock,
) -> list[tuple[str, TurnProcessor]]:
    """Add the launch and dispatch ticks that turn a sealed turn into an action."""

    from intent_platform.application.default_read_only_scenario import (
        DEFAULT_PROMPT_REF,
        DEFAULT_UNDERSTANDING_INSTRUCTIONS,
        model_profile_ref,
    )
    from intent_platform.application.openai_responses_gateway import (
        OpenAIResponsesConfiguration,
        create_openai_responses_gateway,
    )

    from .action_path import build_outbox_worker, build_run_launch_worker

    api_key = settings.openai_api_key
    if api_key is None:
        raise ValueError("the action path requires an OpenAI credential")
    max_output_tokens = 2_048
    gateway = create_openai_responses_gateway(
        api_key=api_key.get_secret_value(),
        configuration=OpenAIResponsesConfiguration(
            model_profile_ref=model_profile_ref(settings.openai_model, max_output_tokens),
            prompt_ref=DEFAULT_PROMPT_REF,
            model=settings.openai_model,
            instructions=DEFAULT_UNDERSTANDING_INSTRUCTIONS,
            max_output_tokens=max_output_tokens,
        ),
    )
    lease_duration = timedelta(seconds=settings.worker_lease_seconds)
    retry_delay = timedelta(seconds=settings.worker_retry_seconds)
    return [
        (
            tenant_id,
            cast(
                TurnProcessor,
                build_run_launch_worker(
                    database=cast(Any, database),
                    shared_client=cast(Any, client),
                    gateway=cast(Any, gateway),
                    tenant_id=tenant_id,
                    worker_id=settings.worker_id,
                    model_name=settings.openai_model,
                    lease_duration=lease_duration,
                    retry_delay=retry_delay,
                    clock=clock,
                ),
            ),
        ),
        (
            tenant_id,
            cast(
                TurnProcessor,
                build_outbox_worker(
                    database=cast(Any, database),
                    shared_client=cast(Any, client),
                    tenant_id=tenant_id,
                    worker_id=settings.worker_id,
                    lease_duration=lease_duration,
                    retry_delay=retry_delay,
                ),
            ),
        ),
    ]


def _build_mongo_repository(
    database: object,
    *,
    client: object,
    tenant_id: str,
) -> TurnAssemblyRepository:
    repository = MongoIngressRepository(
        cast(Any, database),
        client=cast(Any, client),
        tenant_id=tenant_id,
        owns_client=False,
    )
    return cast(TurnAssemblyRepository, repository)


def _build_processor(
    repository: TurnAssemblyRepository,
    *,
    worker_id: str,
    lease_duration: timedelta,
    retry_delay: timedelta,
) -> TurnProcessor:
    return TurnAssemblyWorker(
        repository,
        worker_id=worker_id,
        lease_duration=lease_duration,
        retry_delay=retry_delay,
    )


def _load_mongo_client_factory() -> MongoClientFactory:
    try:
        from pymongo import MongoClient
    except (ImportError, ModuleNotFoundError) as exc:
        raise RuntimeError(
            "PyMongo is required for the worker runtime; install the 'mongo' extra"
        ) from exc
    return cast(MongoClientFactory, MongoClient)


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the turn-assembly worker.")
    parser.add_argument(
        "--env-file",
        help=(
            "Explicit dotenv file for this process. Settings constructors never "
            "discover a local file implicitly."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process one tick for every allowlisted tenant, then exit.",
    )
    return parser


def _configure_process_logging(
    level_name: str,
    *,
    stream: TextIO | None = None,
) -> logging.Logger:
    """Keep provider records bounded while allowing worker diagnostics."""

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.WARNING)
    if not root_logger.handlers:
        root_handler = logging.StreamHandler(stream)
        root_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        root_logger.addHandler(root_handler)
    for handler in root_logger.handlers:
        handler.setLevel(logging.WARNING)

    # PyMongo command DEBUG records contain complete BSON payloads. The
    # provider namespace stays at WARNING even when worker diagnostics are
    # explicitly enabled.
    logging.getLogger("pymongo").setLevel(logging.WARNING)

    worker_logger = logging.getLogger("intent_platform.worker")
    for handler in tuple(worker_logger.handlers):
        worker_logger.removeHandler(handler)
        with suppress(Exception):
            handler.close()
    worker_handler = logging.StreamHandler(stream)
    worker_handler.setLevel(getattr(logging, level_name))
    worker_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    worker_logger.addHandler(worker_handler)
    worker_logger.setLevel(getattr(logging, level_name))
    worker_logger.propagate = False
    return worker_logger


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _argument_parser().parse_args(argv)
    settings = WorkerSettings(_env_file=arguments.env_file)
    logger = _configure_process_logging(settings.log_level)
    exporter: OtlpHttpFlowExporter | None = None
    flow_recorder: FlowRecorder | None = None
    try:
        exporter = (
            OtlpHttpFlowExporter(
                OtlpHttpExporterSettings(
                    endpoint=settings.otlp_http_endpoint,
                    include_logs=False,
                )
            )
            if settings.otlp_http_endpoint is not None
            else None
        )
        flow_recorder = configure_flow_logging(
            LoggingSettings(
                service="worker",
                environment=settings.env,
                level=settings.log_level,
                directory=settings.log_directory,
                max_bytes=settings.log_max_bytes,
                backup_count=settings.log_backup_count,
                console=settings.log_console,
            ),
            exporter=exporter,
        )
        set_flow_recorder(flow_recorder)
    except Exception:
        set_flow_recorder(None)
        if flow_recorder is not None:
            flow_recorder.close()
        if exporter is not None:
            exporter.close()
        raise RuntimeError("worker telemetry initialization failed") from None
    try:
        runtime = create_worker_runtime(settings=settings, logger=logger)
        return runtime.run(once=arguments.once)
    finally:
        set_flow_recorder(None)
        flow_recorder.close()
        if exporter is not None:
            exporter.close()


if __name__ == "__main__":
    raise SystemExit(main())
