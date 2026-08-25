from __future__ import annotations

import logging
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Never, cast
from unittest.mock import patch

from intent_platform.application.run_timing import MIN_ACTION_RUN_LEASE
from intent_platform.application.turn_worker import (
    TurnAssemblyRepository,
    TurnAssemblyTickDisposition,
    TurnAssemblyTickOutcome,
)
from intent_platform.observability import FlowEvent, FlowRecorder, get_flow_recorder
from intent_platform.worker import runtime as worker_runtime
from intent_platform.worker.runtime import (
    Sleeper,
    TurnProcessor,
    WorkerRuntime,
    create_worker_runtime,
)
from intent_platform.worker.settings import WorkerSettings
from pydantic import SecretStr, ValidationError

NOW = datetime(2026, 8, 17, 16, 0, tzinfo=UTC)
SECRET_URI = "mongodb://worker-user:worker-password@mongo.internal:27017/"


class _CaptureExporter:
    def __init__(self) -> None:
        self.events: list[FlowEvent] = []

    def export(self, event: FlowEvent) -> None:
        self.events.append(event)


def _noop_sleep(seconds: float) -> None:
    del seconds


def _settings(
    *,
    tenants: tuple[str, ...] = ("tenant-a", "tenant-b"),
    **updates: object,
) -> WorkerSettings:
    values: dict[str, object] = {
        "worker_tenants": tenants,
        "worker_id": "worker-test-1",
        "worker_poll_seconds": 0.25,
        "worker_lease_seconds": 20.0,
        "worker_retry_seconds": 1.5,
        "mongo_uri": SecretStr(SECRET_URI),
        "mongo_database": "worker_database",
        "log_level": "INFO",
    }
    values.update(updates)
    return WorkerSettings.model_validate(values)


class _FakeClient:
    def __init__(self) -> None:
        self.database = object()
        self.selected_databases: list[str] = []
        self.close_calls = 0

    def __getitem__(self, name: str) -> object:
        self.selected_databases.append(name)
        return self.database

    def close(self) -> None:
        self.close_calls += 1


class _TenantRepository:
    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id


class _RecordingProcessor:
    def __init__(self, tenant_id: str, *, error: Exception | None = None) -> None:
        self.tenant_id = tenant_id
        self.error = error
        self.calls: list[datetime] = []

    def process_once(self, now: datetime) -> TurnAssemblyTickOutcome:
        self.calls.append(now)
        if self.error is not None:
            raise self.error
        return TurnAssemblyTickOutcome(
            disposition=TurnAssemblyTickDisposition.IDLE,
            tenant_id=self.tenant_id,
        )


class _FixedOutcomeProcessor:
    def __init__(self, outcome: TurnAssemblyTickOutcome) -> None:
        self._outcome = outcome

    def process_once(self, now: datetime) -> TurnAssemblyTickOutcome:
        del now
        return self._outcome


class _ComposedRuntime:
    def __init__(self, *, process_error: Exception | None = None) -> None:
        self.client = _FakeClient()
        self.client_calls: list[tuple[str, bool]] = []
        self.repository_calls: list[tuple[object, object, str]] = []
        self.processor_calls: list[tuple[str, str, timedelta, timedelta]] = []
        self.processors: dict[str, _RecordingProcessor] = {}
        self.process_error = process_error

    def client_factory(self, uri: str, *, tz_aware: bool) -> _FakeClient:
        self.client_calls.append((uri, tz_aware))
        return self.client

    def repository_factory(
        self,
        database: object,
        *,
        client: object,
        tenant_id: str,
    ) -> TurnAssemblyRepository:
        self.repository_calls.append((database, client, tenant_id))
        return cast(TurnAssemblyRepository, _TenantRepository(tenant_id))

    def processor_factory(
        self,
        repository: TurnAssemblyRepository,
        *,
        worker_id: str,
        lease_duration: timedelta,
        retry_delay: timedelta,
    ) -> TurnProcessor:
        self.processor_calls.append((repository.tenant_id, worker_id, lease_duration, retry_delay))
        processor = _RecordingProcessor(
            repository.tenant_id,
            error=self.process_error,
        )
        self.processors[repository.tenant_id] = processor
        return processor

    def create(
        self,
        *,
        settings: WorkerSettings,
        sleeper: Sleeper = _noop_sleep,
        logger: logging.Logger | None = None,
    ) -> WorkerRuntime:
        return create_worker_runtime(
            settings=settings,
            mongo_client_factory=self.client_factory,
            repository_factory=self.repository_factory,
            processor_factory=self.processor_factory,
            clock=lambda: NOW,
            sleeper=sleeper,
            logger=logger or logging.getLogger("test.worker.runtime"),
        )


class WorkerSettingsTests(unittest.TestCase):
    def test_csv_environment_is_a_strict_explicit_allowlist(self) -> None:
        environment = {
            "MAS_WORKER_TENANTS": "tenant-a, tenant-b",
            "MAS_WORKER_CONTEXT_MODE": "shadow",
            "MAS_WORKER_CONTEXT_TENANTS": "tenant-b",
            "MAS_WORKER_ID": "worker-env-1",
            "MAS_WORKER_POLL_SECONDS": "0.5",
            "MAS_WORKER_LEASE_SECONDS": "30",
            "MAS_WORKER_RETRY_SECONDS": "1",
            "MAS_MONGO_URI": SECRET_URI,
            "MAS_MONGO_DATABASE": "worker_database",
        }
        with patch.dict(os.environ, environment, clear=True):
            settings = WorkerSettings(_env_file=None)

        self.assertEqual(("tenant-a", "tenant-b"), settings.worker_tenants)
        self.assertEqual("shadow", settings.worker_context_mode)
        self.assertEqual(("tenant-b",), settings.worker_context_tenants)
        self.assertEqual("worker-env-1", settings.worker_id)
        self.assertEqual(0.5, settings.worker_poll_seconds)
        self.assertNotIn(SECRET_URI, repr(settings))
        self.assertNotIn("worker-password", repr(settings))

    def test_dotenv_is_loaded_only_when_its_path_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            dotenv = Path(directory) / "worker.env"
            dotenv.write_text(
                "MAS_WORKER_TENANTS=tenant-file\n"
                "MAS_WORKER_ID=worker-file-1\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                settings = WorkerSettings(_env_file=dotenv)

        self.assertEqual(("tenant-file",), settings.worker_tenants)
        self.assertEqual("worker-file-1", settings.worker_id)

    def test_missing_wildcard_duplicate_or_empty_tenants_are_rejected(self) -> None:
        invalid_values: tuple[object, ...] = (
            (),
            ("*",),
            ("tenant-a", "tenant-a"),
            "tenant-a,,tenant-b",
        )
        for tenants in invalid_values:
            with self.subTest(tenants=tenants), self.assertRaises(ValidationError):
                WorkerSettings.model_validate(
                    {
                        "worker_tenants": tenants,
                        "worker_id": "worker-test-1",
                    }
                )

    def test_lease_must_exceed_poll_interval(self) -> None:
        with self.assertRaises(ValidationError):
            _settings(worker_poll_seconds=10.0, worker_lease_seconds=10.0)

    def test_action_path_requires_the_run_and_commit_lease_window(self) -> None:
        short_read_only = _settings(
            worker_lease_seconds=(
                MIN_ACTION_RUN_LEASE - timedelta(microseconds=1)
            ).total_seconds()
        )
        self.assertFalse(short_read_only.worker_action_path_enabled)

        with self.assertRaisesRegex(ValidationError, "at least 65 seconds"):
            _settings(
                worker_lease_seconds=(
                    MIN_ACTION_RUN_LEASE - timedelta(microseconds=1)
                ).total_seconds(),
                worker_action_path_enabled=True,
                openai_api_key=SecretStr("sk-test-key"),
            )

        settings = _settings(
            worker_lease_seconds=MIN_ACTION_RUN_LEASE.total_seconds(),
            worker_action_path_enabled=True,
            openai_api_key=SecretStr("sk-test-key"),
        )
        self.assertEqual(
            MIN_ACTION_RUN_LEASE.total_seconds(),
            settings.worker_lease_seconds,
        )

    def test_contextual_is_the_default_canonical_target_with_actions_gated(self) -> None:
        settings = _settings()

        self.assertEqual("contextual", settings.worker_context_mode)
        self.assertEqual(settings.worker_tenants, settings.effective_context_tenants)
        self.assertEqual("contextual", settings.canonical_context_target("tenant-a"))
        self.assertEqual("contextual", settings.canonical_context_target("tenant-b"))
        self.assertFalse(settings.shadows_context_for("tenant-a"))
        self.assertFalse(settings.contextual_actions_enabled_for("tenant-a"))

    def test_legacy_is_an_explicit_global_rollback(self) -> None:
        settings = _settings(worker_context_mode="legacy")

        self.assertEqual((), settings.effective_context_tenants)
        self.assertEqual("legacy", settings.canonical_context_target("tenant-a"))
        self.assertEqual("legacy", settings.canonical_context_target("tenant-b"))

        with self.assertRaisesRegex(ValidationError, "must be empty in legacy"):
            _settings(
                worker_context_mode="legacy",
                worker_context_tenants=("tenant-a",),
            )

    def test_shadow_is_never_canonical_and_respects_the_explicit_canary(self) -> None:
        settings = _settings(
            worker_context_mode="shadow",
            worker_context_tenants=("tenant-a",),
        )

        self.assertTrue(settings.shadows_context_for("tenant-a"))
        self.assertFalse(settings.shadows_context_for("tenant-b"))
        self.assertEqual("legacy", settings.canonical_context_target("tenant-a"))
        self.assertEqual("legacy", settings.canonical_context_target("tenant-b"))

    def test_contextual_subset_has_one_explicit_canonical_target_per_tenant(self) -> None:
        settings = _settings(
            worker_context_mode="contextual",
            worker_context_tenants=("tenant-a",),
            worker_action_path_enabled=True,
            openai_api_key=SecretStr("sk-test-key"),
            worker_lease_seconds=MIN_ACTION_RUN_LEASE.total_seconds(),
        )

        self.assertEqual("contextual", settings.canonical_context_target("tenant-a"))
        self.assertEqual("legacy", settings.canonical_context_target("tenant-b"))
        # Contextual understanding is a valid first canary while business
        # actions remain behind their own disabled gate.
        self.assertFalse(settings.contextual_actions_enabled_for("tenant-a"))

    def test_context_tenant_allowlist_is_strict_and_worker_scoped(self) -> None:
        invalid_values: tuple[object, ...] = (
            ("tenant-a", "tenant-a"),
            ("tenant-c",),
            ("*",),
            "tenant-a,,tenant-b",
        )
        for tenants in invalid_values:
            with self.subTest(tenants=tenants), self.assertRaises(ValidationError):
                _settings(worker_context_tenants=tenants)

        with self.assertRaisesRegex(ValueError, "outside the worker tenant"):
            _settings().canonical_context_target("tenant-c")

    def test_context_actions_require_both_contextual_and_action_path_gates(self) -> None:
        for updates in (
            {
                "worker_context_mode": "legacy",
                "worker_context_actions_enabled": True,
            },
            {
                "worker_context_mode": "shadow",
                "worker_context_actions_enabled": True,
            },
            {
                "worker_context_mode": "contextual",
                "worker_context_actions_enabled": True,
            },
        ):
            with self.subTest(updates=updates), self.assertRaises(ValidationError):
                _settings(**updates)

        settings = _settings(
            tenants=("tenant-a", "tenant-b"),
            worker_context_mode="contextual",
            worker_context_tenants=("tenant-a",),
            worker_context_actions_enabled=True,
            worker_action_path_enabled=True,
            openai_api_key=SecretStr("sk-test-key"),
            worker_lease_seconds=MIN_ACTION_RUN_LEASE.total_seconds(),
        )
        self.assertTrue(settings.contextual_actions_enabled_for("tenant-a"))
        self.assertFalse(settings.contextual_actions_enabled_for("tenant-b"))


class WorkerRuntimeTests(unittest.TestCase):
    def test_valid_colon_ids_cannot_make_optional_telemetry_fail_a_tick(self) -> None:
        capture = _CaptureExporter()
        settings = _settings(
            tenants=("tenant:a",),
            worker_id="worker:1",
        )
        flow_logger = logging.getLogger("test.worker.colon-ids.flow")
        flow_logger.handlers[:] = [logging.NullHandler()]
        flow_logger.propagate = False
        runtime = WorkerRuntime(
            settings=settings,
            client=_FakeClient(),
            processors=(("tenant:a", _RecordingProcessor("tenant:a")),),
            clock=lambda: NOW,
            sleeper=_noop_sleep,
            logger=logging.getLogger("test.worker.colon-ids"),
            flow_recorder=FlowRecorder(
                service="worker",
                environment="test",
                logger=flow_logger,
                exporter=capture,
            ),
        )

        outcomes = runtime.process_cycle()

        self.assertEqual(len(outcomes), 1)
        self.assertEqual(len(capture.events), 1)
        self.assertEqual(capture.events[0].reason_code, "metadata_rejected")
        self.assertIsNone(capture.events[0].tenant_id)
        self.assertIsNone(capture.events[0].worker_id)
        self.assertNotIn("tenant:a", repr(capture.events))
        self.assertNotIn("worker:1", repr(capture.events))

    def test_idle_ticks_are_debug_and_work_ticks_are_info(self) -> None:
        settings = _settings()
        client = _FakeClient()
        logger = logging.getLogger("test.worker.tick-levels")
        processors: tuple[tuple[str, TurnProcessor], ...] = (
            (
                "tenant-a",
                _FixedOutcomeProcessor(
                    TurnAssemblyTickOutcome(
                        disposition=TurnAssemblyTickDisposition.IDLE,
                        tenant_id="tenant-a",
                    )
                ),
            ),
            (
                "tenant-b",
                _FixedOutcomeProcessor(
                    TurnAssemblyTickOutcome(
                        disposition=TurnAssemblyTickDisposition.EVENT_APPLIED,
                        tenant_id="tenant-b",
                        conversation_id="conversation-1",
                        event_id="event-1",
                        turn_id="turn-1",
                    )
                ),
            ),
        )
        runtime = WorkerRuntime(
            settings=settings,
            client=client,
            processors=processors,
            clock=lambda: NOW,
            sleeper=_noop_sleep,
            logger=logger,
        )

        with self.assertLogs(logger, level="DEBUG") as captured:
            runtime.run(once=True)

        tick_logs = [line for line in captured.output if "worker_tick" in line]
        self.assertEqual(2, len(tick_logs))
        self.assertTrue(tick_logs[0].startswith("DEBUG:"), tick_logs[0])
        self.assertTrue(tick_logs[1].startswith("INFO:"), tick_logs[1])

    def test_startup_says_whether_the_action_path_is_running(self) -> None:
        # A worker with the action path off assembles turns and looks healthy
        # while producing no runs at all, so startup has to say which it is.
        logger = logging.getLogger("test.worker.startup")
        idle = TurnAssemblyTickOutcome(
            disposition=TurnAssemblyTickDisposition.IDLE,
            tenant_id="tenant-a",
        )
        processors: tuple[tuple[str, TurnProcessor], ...] = (
            ("tenant-a", _FixedOutcomeProcessor(idle)),
            ("tenant-b", _FixedOutcomeProcessor(idle.model_copy(update={"tenant_id": "tenant-b"}))),
            ("tenant-a", _FixedOutcomeProcessor(idle)),
        )
        for enabled, expected in ((False, "action_path=off"), (True, "action_path=on")):
            with self.subTest(enabled=enabled):
                runtime = WorkerRuntime(
                    settings=_settings(
                        worker_action_path_enabled=enabled,
                        openai_api_key=SecretStr("sk-test-credential"),
                        worker_lease_seconds=MIN_ACTION_RUN_LEASE.total_seconds(),
                    ),
                    client=_FakeClient(),
                    processors=processors,
                    clock=lambda: NOW,
                    sleeper=_noop_sleep,
                    logger=logger,
                )

                with self.assertLogs(logger, level="INFO") as captured:
                    runtime.run(once=True)

                start = next(line for line in captured.output if "worker_start" in line)
                self.assertIn(expected, start)
                # Tenants and processors are different counts; the log used to
                # report the processor count under the tenant label.
                self.assertIn("tenants=2", start)
                self.assertIn("processors=3", start)

    def test_once_processes_only_allowlisted_tenants_with_one_shared_client(self) -> None:
        settings = _settings()
        composition = _ComposedRuntime()

        runtime = composition.create(
            settings=settings,
            sleeper=lambda seconds: self.fail(f"unexpected sleep {seconds}"),
        )
        result = runtime.run(once=True)

        self.assertEqual(0, result)
        self.assertTrue(runtime.closed)
        self.assertEqual(1, composition.client.close_calls)
        self.assertEqual([(SECRET_URI, True)], composition.client_calls)
        self.assertEqual(["worker_database"], composition.client.selected_databases)
        self.assertEqual(
            ["tenant-a", "tenant-b"],
            [call[2] for call in composition.repository_calls],
        )
        self.assertTrue(
            all(call[0] is composition.client.database for call in composition.repository_calls)
        )
        self.assertTrue(all(call[1] is composition.client for call in composition.repository_calls))
        self.assertEqual(
            [
                (
                    "tenant-a",
                    "worker-test-1",
                    timedelta(seconds=20),
                    timedelta(seconds=1.5),
                ),
                (
                    "tenant-b",
                    "worker-test-1",
                    timedelta(seconds=20),
                    timedelta(seconds=1.5),
                ),
            ],
            composition.processor_calls,
        )
        self.assertEqual([NOW], composition.processors["tenant-a"].calls)
        self.assertEqual([NOW], composition.processors["tenant-b"].calls)

    def test_continuous_loop_handles_keyboard_interrupt_and_closes(self) -> None:
        settings = _settings(tenants=("tenant-a",))
        composition = _ComposedRuntime()
        sleeps: list[float] = []

        def interrupting_sleep(seconds: float) -> Never:
            sleeps.append(seconds)
            raise KeyboardInterrupt

        runtime = composition.create(
            settings=settings,
            sleeper=interrupting_sleep,
        )
        result = runtime.run(once=False)

        self.assertEqual(0, result)
        self.assertEqual([0.25], sleeps)
        self.assertEqual([NOW], composition.processors["tenant-a"].calls)
        self.assertEqual(1, composition.client.close_calls)
        runtime.close()
        self.assertEqual(1, composition.client.close_calls)

    def test_provider_failure_is_sanitized_in_logs_and_exception(self) -> None:
        settings = _settings(tenants=("tenant-a",))
        failure = RuntimeError(f"provider failed at {SECRET_URI}")
        composition = _ComposedRuntime(process_error=failure)
        logger = logging.getLogger("test.worker.safe-logs")
        runtime = composition.create(settings=settings, logger=logger)

        with (
            self.assertLogs(logger, level="ERROR") as captured,
            self.assertRaisesRegex(RuntimeError, "worker cycle failed") as caught,
        ):
            runtime.run(once=True)

        output = "\n".join(captured.output) + str(caught.exception)
        self.assertNotIn(SECRET_URI, output)
        self.assertNotIn("worker-password", output)
        self.assertEqual(1, composition.client.close_calls)

    def test_initialization_failure_is_sanitized_and_closes_partial_client(self) -> None:
        settings = _settings(tenants=("tenant-a",))
        client = _FakeClient()

        def failing_repository(
            database: object,
            *,
            client: object,
            tenant_id: str,
        ) -> TurnAssemblyRepository:
            del database, client, tenant_id
            raise RuntimeError(f"provider failed at {SECRET_URI}")

        with self.assertRaisesRegex(
            RuntimeError,
            "worker runtime initialization failed",
        ) as caught:
            create_worker_runtime(
                settings=settings,
                mongo_client_factory=lambda uri, **kwargs: client,
                repository_factory=failing_repository,
            )

        self.assertNotIn(SECRET_URI, str(caught.exception))
        self.assertEqual(1, client.close_calls)

    def test_processor_scope_mismatch_fails_closed(self) -> None:
        settings = _settings(tenants=("tenant-a",))
        composition = _ComposedRuntime()

        def wrong_processor(
            repository: TurnAssemblyRepository,
            *,
            worker_id: str,
            lease_duration: timedelta,
            retry_delay: timedelta,
        ) -> TurnProcessor:
            del repository, worker_id, lease_duration, retry_delay
            return _RecordingProcessor("tenant-b")

        runtime = create_worker_runtime(
            settings=settings,
            mongo_client_factory=composition.client_factory,
            repository_factory=composition.repository_factory,
            processor_factory=wrong_processor,
            clock=lambda: NOW,
            sleeper=lambda seconds: None,
            logger=logging.getLogger("test.worker.scope"),
        )
        with self.assertRaisesRegex(RuntimeError, "worker cycle failed"):
            runtime.run(once=True)
        self.assertEqual(1, composition.client.close_calls)


class ActionPathCompositionTests(unittest.TestCase):
    """The action path changes user roles, so it must never switch itself on."""

    def test_the_action_path_is_off_unless_it_is_explicitly_enabled(self) -> None:
        self.assertFalse(_settings().worker_action_path_enabled)

    def test_enabling_the_action_path_without_a_credential_is_refused(self) -> None:
        # Built without the env file on purpose: the developer's local .env may
        # define a credential, and this contract must hold on a clean machine.
        with self.assertRaises(ValidationError):
            WorkerSettings(
                _env_file=None,
                worker_tenants=("tenant-a",),
                worker_id="worker-test-1",
                mongo_uri=SecretStr(SECRET_URI),
                worker_action_path_enabled=True,
                openai_api_key=None,
                worker_lease_seconds=MIN_ACTION_RUN_LEASE.total_seconds(),
            )

    def test_a_read_only_worker_composes_one_tick_per_tenant(self) -> None:
        composition = _ComposedRuntime()

        runtime = composition.create(settings=_settings())

        self.assertEqual(2, len(runtime._processors))  # noqa: SLF001

    def test_an_enabled_worker_adds_launch_and_dispatch_ticks(self) -> None:
        settings = _settings(
            tenants=("tenant-a",),
            worker_action_path_enabled=True,
            openai_api_key=SecretStr("sk-test-key"),
            worker_lease_seconds=MIN_ACTION_RUN_LEASE.total_seconds(),
        )
        composition = _ComposedRuntime()
        launch = _RecordingProcessor("tenant-a")
        dispatch = _RecordingProcessor("tenant-a")

        with patch.object(
            worker_runtime,
            "_build_action_path_processors",
            return_value=[("tenant-a", launch), ("tenant-a", dispatch)],
        ) as build_action_path:
            runtime = composition.create(settings=settings)

        self.assertEqual(3, len(runtime._processors))  # noqa: SLF001
        self.assertIs(
            runtime._clock,  # noqa: SLF001 - assert one composition clock
            build_action_path.call_args.kwargs["clock"],
        )
        runtime.process_cycle()
        self.assertEqual([NOW], launch.calls)
        self.assertEqual([NOW], dispatch.calls)

    def test_a_tick_outside_the_allowlist_fails_closed(self) -> None:
        settings = _settings(
            tenants=("tenant-a",),
            worker_action_path_enabled=True,
            openai_api_key=SecretStr("sk-test-key"),
            worker_lease_seconds=MIN_ACTION_RUN_LEASE.total_seconds(),
        )
        composition = _ComposedRuntime()

        with (
            patch.object(
                worker_runtime,
                "_build_action_path_processors",
                return_value=[("tenant-b", _RecordingProcessor("tenant-b"))],
            ),
            self.assertRaises(RuntimeError),
        ):
            composition.create(settings=settings)


class WorkerCliTests(unittest.TestCase):
    def test_debug_configuration_never_enables_provider_payload_logs(self) -> None:
        output = StringIO()
        root_logger = logging.getLogger()
        worker_logger = logging.getLogger("intent_platform.worker")
        provider_logger = logging.getLogger("pymongo.command")
        pymongo_logger = logging.getLogger("pymongo")
        logger_state = tuple(
            (
                logger,
                logger.level,
                logger.propagate,
                tuple(logger.handlers),
            )
            for logger in (
                root_logger,
                worker_logger,
                provider_logger,
                pymongo_logger,
            )
        )
        root_handler_levels = tuple((handler, handler.level) for handler in root_logger.handlers)
        try:
            configured = worker_runtime._configure_process_logging(
                _settings(log_level="DEBUG").log_level,
                stream=output,
            )
            provider_logger.debug("sensitive-provider-marker")
            provider_logger.info("sensitive-provider-marker")
            configured.debug("worker-debug-marker")
            for handler in configured.handlers:
                handler.flush()
        finally:
            for logger, level, propagate, handlers in logger_state:
                logger.handlers.clear()
                logger.handlers.extend(handlers)
                logger.setLevel(level)
                logger.propagate = propagate
            for handler, level in root_handler_levels:
                handler.setLevel(level)

        rendered = output.getvalue()
        self.assertNotIn("sensitive-provider-marker", rendered)
        self.assertIn("worker-debug-marker", rendered)

    def test_main_once_builds_runtime_and_runs_one_cycle(self) -> None:
        settings = _settings(tenants=("tenant-a",))
        logger = logging.getLogger("test.worker.cli")

        class _FakeRuntime:
            def __init__(self) -> None:
                self.once_values: list[bool] = []

            def run(self, *, once: bool) -> int:
                self.once_values.append(once)
                return 0

        runtime = _FakeRuntime()
        with (
            patch.object(
                worker_runtime,
                "WorkerSettings",
                return_value=settings,
            ) as settings_factory,
            patch.object(
                worker_runtime,
                "_configure_process_logging",
                return_value=logger,
            ) as configure_logging,
            patch.object(
                worker_runtime,
                "create_worker_runtime",
                return_value=runtime,
            ) as create_runtime,
        ):
            result = worker_runtime.main(
                ["--once", "--env-file", "C:/runtime/worker.env"]
            )

        self.assertEqual(0, result)
        self.assertEqual([True], runtime.once_values)
        settings_factory.assert_called_once_with(_env_file="C:/runtime/worker.env")
        configure_logging.assert_called_once_with(settings.log_level)
        create_runtime.assert_called_once_with(
            settings=settings,
            logger=logger,
            heartbeat_sink_factory=worker_runtime._build_mongo_heartbeat_sink,
        )

    def test_logging_configuration_failure_closes_optional_exporter(self) -> None:
        settings = _settings(
            tenants=("tenant-a",),
            otlp_http_endpoint="http://127.0.0.1:4318",
        )
        logger = logging.getLogger("test.worker.cli.telemetry-failure")

        class _FakeExporter:
            def __init__(self) -> None:
                self.close_calls = 0

            def close(self) -> None:
                self.close_calls += 1

        exporter = _FakeExporter()
        with (
            patch.object(worker_runtime, "WorkerSettings", return_value=settings),
            patch.object(
                worker_runtime,
                "_configure_process_logging",
                return_value=logger,
            ),
            patch.object(
                worker_runtime,
                "OtlpHttpFlowExporter",
                return_value=exporter,
            ) as exporter_factory,
            patch.object(
                worker_runtime,
                "configure_flow_logging",
                side_effect=OSError("secret log path"),
            ),
            self.assertRaisesRegex(
                RuntimeError,
                "worker telemetry initialization failed",
            ),
        ):
            worker_runtime.main(["--once"])

        otlp_settings = exporter_factory.call_args.args[0]
        self.assertFalse(otlp_settings.include_logs)
        self.assertEqual(exporter.close_calls, 1)
        self.assertIsNone(get_flow_recorder())


if __name__ == "__main__":
    unittest.main()
