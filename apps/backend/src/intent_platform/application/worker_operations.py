from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal, Protocol

from pydantic import Field, StringConstraints, model_validator

from intent_platform.domain.base import ContractModel, OpaqueId, ReasonCode, UtcDateTime
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.storage.errors import IdentityRepositoryError

WorkerOperationsWindow = Literal["15m", "1h", "24h"]
OperationalId = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$"),
]
OperationalName = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,79}$"),
]

WORKER_OPERATIONS_SCAN_LIMIT = 5_000
WORKER_OPERATIONS_RECENT_FAILURE_LIMIT = 50
WORKER_OPERATIONS_HEARTBEAT_LIMIT = 8
WORKER_MODEL_CALL_CEILING = ExecutionLimits.PLATFORM_MAX_MODEL_CALLS

_WINDOWS: dict[WorkerOperationsWindow, timedelta] = {
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
}


class WorkerRuntimeState(StrEnum):
    ONLINE = "online"
    BUSY = "busy"
    STALE = "stale"
    UNKNOWN = "unknown"
    INSTANCE_CONFLICT = "instance_conflict"
    STOPPED = "stopped"
    FAILED = "failed"


class WorkerHeartbeatState(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"


class WorkerQueueName(StrEnum):
    ASSEMBLY_EVENTS = "assembly_events"
    TURN_CANDIDATES = "turn_candidates"
    RUN_LAUNCH = "run_launch"
    ACTION_OUTBOX = "action_outbox"


class WorkerFailureStage(StrEnum):
    ASSEMBLE = "assemble"
    LAUNCH = "launch"
    EXECUTE = "execute"
    RECEIPT = "receipt"


class WorkerFailureKind(StrEnum):
    RETRY = "retry"
    DEAD_LETTER = "dead_letter"
    RECEIPT_FAILURE = "receipt_failure"
    RECONCILIATION = "reconciliation"


class WorkerScanCoverage(ContractModel):
    """State exactly how much of a bounded operational source was inspected."""

    source: OperationalName
    scanned: Annotated[int, Field(ge=0)]
    limit: Annotated[int, Field(ge=1, le=WORKER_OPERATIONS_SCAN_LIMIT)]
    truncated: bool = False

    @model_validator(mode="after")
    def validate_bound(self) -> WorkerScanCoverage:
        if self.scanned > self.limit:
            raise ValueError("scan coverage cannot exceed its declared limit")
        if self.truncated and self.scanned != self.limit:
            raise ValueError("a truncated scan must consume its complete bounded limit")
        return self


class WorkerRuntimeHeartbeat(ContractModel):
    """Safe, diagnostic process state; never business authority."""

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: OpaqueId
    worker_id: OperationalId
    instance_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    environment: OperationalName
    state: WorkerHeartbeatState
    started_at: UtcDateTime
    updated_at: UtcDateTime
    expires_at: UtcDateTime
    poll_seconds: Annotated[float, Field(gt=0, le=60, allow_inf_nan=False)]
    lease_seconds: Annotated[float, Field(gt=0, le=600, allow_inf_nan=False)]
    action_path_enabled: bool
    current_stage: OperationalName | None = None
    last_status: OperationalName | None = None
    last_tick_started_at: UtcDateTime | None = None
    last_tick_finished_at: UtcDateTime | None = None
    reason_code: ReasonCode | None = None

    @model_validator(mode="after")
    def validate_lifecycle(self) -> WorkerRuntimeHeartbeat:
        if self.updated_at < self.started_at:
            raise ValueError("heartbeat update cannot precede process start")
        if self.expires_at <= self.updated_at:
            raise ValueError("heartbeat expiry must follow its update")
        if (
            self.last_tick_started_at is not None
            and self.last_tick_started_at < self.started_at
        ):
            raise ValueError("tick start cannot precede process start")
        if (
            self.last_tick_finished_at is not None
            and self.last_tick_finished_at < self.started_at
        ):
            raise ValueError("tick finish cannot precede process start")
        if (
            self.last_tick_started_at is not None
            and self.last_tick_finished_at is not None
            and self.last_tick_finished_at < self.last_tick_started_at
        ):
            raise ValueError("tick finish cannot precede its start")
        if (
            self.last_tick_started_at is not None
            and self.last_tick_started_at > self.updated_at
        ):
            raise ValueError("tick start cannot follow heartbeat update")
        if (
            self.last_tick_finished_at is not None
            and self.last_tick_finished_at > self.updated_at
        ):
            raise ValueError("tick finish cannot follow heartbeat update")
        if self.current_stage is not None and self.state != WorkerHeartbeatState.RUNNING:
            raise ValueError("only a running heartbeat may identify a current stage")
        if self.state == WorkerHeartbeatState.RUNNING and self.reason_code is not None:
            raise ValueError("a running heartbeat cannot carry a terminal reason")
        if self.state != WorkerHeartbeatState.RUNNING and self.reason_code is None:
            raise ValueError("a terminal heartbeat requires a reason code")
        return self


class WorkerRuntimeInstance(ContractModel):
    worker_id: OperationalId
    instance_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    state: WorkerRuntimeState
    started_at: UtcDateTime
    last_observed_at: UtcDateTime
    current_stage: OperationalName | None = None
    last_status: OperationalName | None = None
    last_tick_started_at: UtcDateTime | None = None
    last_tick_finished_at: UtcDateTime | None = None
    poll_seconds: Annotated[float, Field(gt=0, le=60, allow_inf_nan=False)]
    lease_seconds: Annotated[float, Field(gt=0, le=600, allow_inf_nan=False)]
    action_path_enabled: bool
    reason_code: ReasonCode | None = None


class WorkerRuntimeDiagnostic(ContractModel):
    """Bounded heartbeat view. Its source is diagnostic and may be absent."""

    authority: Literal["diagnostic"] = "diagnostic"
    state: WorkerRuntimeState
    instances: Annotated[
        tuple[WorkerRuntimeInstance, ...],
        Field(max_length=WORKER_OPERATIONS_HEARTBEAT_LIMIT),
    ] = ()
    coverage: WorkerScanCoverage

    @model_validator(mode="after")
    def validate_state(self) -> WorkerRuntimeDiagnostic:
        if not self.instances and self.state != WorkerRuntimeState.UNKNOWN:
            raise ValueError("an empty heartbeat view must be unknown")
        if self.instances and self.state == WorkerRuntimeState.UNKNOWN:
            raise ValueError("a populated heartbeat view cannot be unknown")
        return self


class WorkerQueueSnapshot(ContractModel):
    authority: Literal["durable"] = "durable"
    queue: WorkerQueueName
    ready: Annotated[int, Field(ge=0)] = 0
    scheduled: Annotated[int, Field(ge=0)] = 0
    leased_live: Annotated[int, Field(ge=0)] = 0
    expired_leases: Annotated[int, Field(ge=0)] = 0
    retries: Annotated[int, Field(ge=0)] = 0
    dead_letters_in_window: Annotated[int, Field(ge=0)] = 0
    oldest_due_at: UtcDateTime | None = None
    oldest_due_age_ms: Annotated[int | None, Field(ge=0)] = None
    counts_are_lower_bounds: bool = False
    coverage: Annotated[tuple[WorkerScanCoverage, ...], Field(min_length=1, max_length=2)]

    @model_validator(mode="after")
    def validate_coverage(self) -> WorkerQueueSnapshot:
        truncated = any(item.truncated for item in self.coverage)
        if self.counts_are_lower_bounds != truncated:
            raise ValueError("queue lower-bound flag must match its bounded scans")
        if (self.oldest_due_at is None) != (self.oldest_due_age_ms is None):
            raise ValueError("oldest due timestamp and age must move together")
        return self


class WorkerUsageSummary(ContractModel):
    authority: Literal["durable"] = "durable"
    runs_scanned: Annotated[int, Field(ge=0)] = 0
    runs_with_usage: Annotated[int, Field(ge=0)] = 0
    records_missing_usage: Annotated[int, Field(ge=0)] = 0
    model_calls: Annotated[int, Field(ge=0)] = 0
    model_call_ceiling: Annotated[
        int,
        Field(ge=WORKER_MODEL_CALL_CEILING, le=WORKER_MODEL_CALL_CEILING),
    ] = WORKER_MODEL_CALL_CEILING
    max_model_calls_observed: Annotated[int, Field(ge=0)] = 0
    model_call_ceiling_violations: Annotated[int, Field(ge=0)] = 0
    read_calls: Annotated[int, Field(ge=0)] = 0
    input_tokens: Annotated[int, Field(ge=0)] = 0
    output_tokens: Annotated[int, Field(ge=0)] = 0
    total_tokens: Annotated[int, Field(ge=0)] = 0
    cached_input_tokens: None = None
    cost_microunits: Annotated[int, Field(ge=0)] = 0
    model_latency_ms: Annotated[int, Field(ge=0)] = 0
    max_parallel_reads_observed: Annotated[int, Field(ge=0, le=4)] = 0
    coverage: WorkerScanCoverage

    @model_validator(mode="after")
    def validate_totals(self) -> WorkerUsageSummary:
        if self.runs_with_usage + self.records_missing_usage != self.runs_scanned:
            raise ValueError("usage coverage must classify every scanned run")
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("total token usage must equal input plus output")
        if self.max_model_calls_observed > self.model_calls:
            raise ValueError("maximum model calls cannot exceed their aggregate")
        if self.model_call_ceiling_violations > self.runs_with_usage:
            raise ValueError("model-call ceiling violations cannot exceed measured runs")
        observed_violation = self.max_model_calls_observed > self.model_call_ceiling
        if observed_violation != (self.model_call_ceiling_violations > 0):
            raise ValueError("model-call ceiling violation summary is inconsistent")
        return self


class WorkerActivitySummary(ContractModel):
    authority: Literal["durable"] = "durable"
    ingress_accepted: Annotated[int, Field(ge=0)] = 0
    turns_sealed: Annotated[int, Field(ge=0)] = 0
    runs_recorded: Annotated[int, Field(ge=0)] = 0
    no_action_runs: Annotated[int, Field(ge=0)] = 0
    enqueued_action_runs: Annotated[int, Field(ge=0)] = 0
    completed_commands: Annotated[int, Field(ge=0)] = 0
    delivered_replies: Annotated[int, Field(ge=0)] = 0
    coverage: Annotated[tuple[WorkerScanCoverage, ...], Field(min_length=2, max_length=5)]


class WorkerFailureEvent(ContractModel):
    stage: WorkerFailureStage
    kind: WorkerFailureKind
    reason_code: ReasonCode
    observed_at: UtcDateTime
    run_id: OpaqueId | None = None
    command_id: OpaqueId | None = None


class WorkerFailuresSummary(ContractModel):
    authority: Literal["durable"] = "durable"
    retrying_now: Annotated[int, Field(ge=0)] = 0
    dead_letters_in_window: Annotated[int, Field(ge=0)] = 0
    unsuccessful_receipts_in_window: Annotated[int, Field(ge=0)] = 0
    reconciliation_required_in_window: Annotated[int, Field(ge=0)] = 0
    recent: Annotated[
        tuple[WorkerFailureEvent, ...],
        Field(max_length=WORKER_OPERATIONS_RECENT_FAILURE_LIMIT),
    ] = ()
    coverage: Annotated[tuple[WorkerScanCoverage, ...], Field(min_length=1, max_length=8)]


class WorkerOperationsSnapshot(ContractModel):
    schema_version: Literal["1.0"] = "1.0"
    tenant_id: OpaqueId
    generated_at: UtcDateTime
    window: WorkerOperationsWindow
    runtime: WorkerRuntimeDiagnostic
    queues: Annotated[tuple[WorkerQueueSnapshot, ...], Field(min_length=4, max_length=4)]
    usage: WorkerUsageSummary
    activity: WorkerActivitySummary
    failures: WorkerFailuresSummary

    @model_validator(mode="after")
    def validate_queues(self) -> WorkerOperationsSnapshot:
        actual = tuple(item.queue for item in self.queues)
        expected = tuple(WorkerQueueName)
        if actual != expected:
            raise ValueError("worker queues must be complete and in canonical order")
        return self


class WorkerOperationsRepositorySnapshot(ContractModel):
    """Strict storage projection before diagnostic freshness is derived."""

    tenant_id: OpaqueId
    heartbeats: Annotated[
        tuple[WorkerRuntimeHeartbeat, ...],
        Field(max_length=WORKER_OPERATIONS_HEARTBEAT_LIMIT),
    ]
    heartbeat_coverage: WorkerScanCoverage
    queues: Annotated[tuple[WorkerQueueSnapshot, ...], Field(min_length=4, max_length=4)]
    usage: WorkerUsageSummary
    activity: WorkerActivitySummary
    failures: WorkerFailuresSummary


class WorkerOperationsRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def snapshot(
        self,
        *,
        now: datetime,
        since: datetime,
        scan_limit: int,
        recent_failure_limit: int,
        heartbeat_limit: int,
    ) -> WorkerOperationsRepositorySnapshot: ...


class WorkerHeartbeatSink(Protocol):
    def write(self, heartbeat: WorkerRuntimeHeartbeat) -> None: ...


class WorkerOperationsRepositoryError(RuntimeError):
    """Storage could not return a trustworthy bounded projection."""


class WorkerOperationsServiceError(RuntimeError):
    """Base error exposed through the read-only admin operations boundary."""


class WorkerOperationsRejected(WorkerOperationsServiceError):
    """The request violated the fixed bounded query contract."""


class WorkerOperationsUnavailable(WorkerOperationsServiceError):
    """The tenant-scoped operational projection is unavailable."""


WorkerOperationsRepositoryFactory = Callable[[str], WorkerOperationsRepository]


class WorkerOperationsApplicationService:
    """Build one bounded tenant view without treating diagnostics as authority."""

    def __init__(self, *, repository_factory: WorkerOperationsRepositoryFactory) -> None:
        self._repository_factory = repository_factory

    def get_snapshot(
        self,
        *,
        tenant_id: str,
        window: WorkerOperationsWindow,
        now: datetime,
    ) -> WorkerOperationsSnapshot:
        if window not in _WINDOWS:
            raise WorkerOperationsRejected("worker operations window is unsupported")
        observed_at = _utc_datetime(now)
        repository = self._repository_factory(tenant_id)
        if repository.tenant_id != tenant_id:
            raise WorkerOperationsUnavailable(
                "worker operations repository tenant scope does not match"
            )
        with _translated_failures():
            stored = repository.snapshot(
                now=observed_at,
                since=observed_at - _WINDOWS[window],
                scan_limit=WORKER_OPERATIONS_SCAN_LIMIT,
                recent_failure_limit=WORKER_OPERATIONS_RECENT_FAILURE_LIMIT,
                heartbeat_limit=WORKER_OPERATIONS_HEARTBEAT_LIMIT,
            )
            if stored.tenant_id != tenant_id:
                raise WorkerOperationsUnavailable(
                    "worker operations repository returned another tenant"
                )
            return WorkerOperationsSnapshot(
                tenant_id=tenant_id,
                generated_at=observed_at,
                window=window,
                runtime=_runtime_diagnostic(
                    stored.heartbeats,
                    coverage=stored.heartbeat_coverage,
                    now=observed_at,
                ),
                queues=stored.queues,
                usage=stored.usage,
                activity=stored.activity,
                failures=stored.failures,
            )


def _runtime_diagnostic(
    heartbeats: tuple[WorkerRuntimeHeartbeat, ...],
    *,
    coverage: WorkerScanCoverage,
    now: datetime,
) -> WorkerRuntimeDiagnostic:
    instances = tuple(_runtime_instance(item, now=now) for item in heartbeats)
    if not instances:
        state = WorkerRuntimeState.UNKNOWN
    else:
        active_ids: dict[str, int] = {}
        for instance in instances:
            if instance.state in {WorkerRuntimeState.ONLINE, WorkerRuntimeState.BUSY}:
                active_ids[instance.worker_id] = active_ids.get(instance.worker_id, 0) + 1
        if any(count > 1 for count in active_ids.values()):
            state = WorkerRuntimeState.INSTANCE_CONFLICT
        else:
            priority = (
                WorkerRuntimeState.FAILED,
                WorkerRuntimeState.BUSY,
                WorkerRuntimeState.ONLINE,
                WorkerRuntimeState.STALE,
                WorkerRuntimeState.STOPPED,
            )
            state = next(
                candidate
                for candidate in priority
                if any(instance.state == candidate for instance in instances)
            )
    return WorkerRuntimeDiagnostic(
        state=state,
        instances=instances,
        coverage=coverage,
    )


def _runtime_instance(
    heartbeat: WorkerRuntimeHeartbeat,
    *,
    now: datetime,
) -> WorkerRuntimeInstance:
    if heartbeat.state == WorkerHeartbeatState.FAILED:
        state = WorkerRuntimeState.FAILED
    elif heartbeat.state == WorkerHeartbeatState.STOPPED:
        state = WorkerRuntimeState.STOPPED
    else:
        stale_after = timedelta(
            seconds=max(
                5.0,
                heartbeat.lease_seconds + (heartbeat.poll_seconds * 3),
            )
        )
        if now - heartbeat.updated_at > stale_after:
            state = WorkerRuntimeState.STALE
        elif heartbeat.current_stage is not None:
            state = WorkerRuntimeState.BUSY
        else:
            state = WorkerRuntimeState.ONLINE
    return WorkerRuntimeInstance(
        worker_id=heartbeat.worker_id,
        instance_id=heartbeat.instance_id,
        state=state,
        started_at=heartbeat.started_at,
        last_observed_at=heartbeat.updated_at,
        current_stage=heartbeat.current_stage,
        last_status=heartbeat.last_status,
        last_tick_started_at=heartbeat.last_tick_started_at,
        last_tick_finished_at=heartbeat.last_tick_finished_at,
        poll_seconds=heartbeat.poll_seconds,
        lease_seconds=heartbeat.lease_seconds,
        action_path_enabled=heartbeat.action_path_enabled,
        reason_code=heartbeat.reason_code,
    )


def _utc_datetime(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise WorkerOperationsRejected("worker operations now must be timezone-aware")
    return value.astimezone(UTC)


@contextmanager
def _translated_failures() -> Iterator[None]:
    try:
        yield
    except WorkerOperationsServiceError:
        raise
    except (WorkerOperationsRepositoryError, IdentityRepositoryError) as exc:
        raise WorkerOperationsUnavailable(
            "worker operations storage is unavailable"
        ) from exc
    except (TypeError, ValueError) as exc:
        raise WorkerOperationsUnavailable(
            "worker operations storage returned an invalid projection"
        ) from exc
