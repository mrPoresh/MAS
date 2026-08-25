from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from intent_platform.application.worker_operations import (
    WORKER_MODEL_CALL_CEILING,
    OperationalId,
    OperationalName,
    WorkerOperationsSnapshot,
    WorkerOperationsWindow,
    WorkerQueueName,
    WorkerQueueSnapshot,
    WorkerRuntimeState,
    WorkerScanCoverage,
)
from intent_platform.domain.base import OpaqueId, ReasonCode, UtcDateTime

from .models import StrictApiModel


class AdminWorkerOperationsQuery(StrictApiModel):
    window: WorkerOperationsWindow = "1h"


class AdminWorkerCoverage(StrictApiModel):
    scan_cap: Annotated[int, Field(ge=1, le=5_000)]
    scanned_runs: Annotated[int, Field(ge=0, le=5_000)]
    complete: bool


class AdminWorkerRuntimeStatus(StrictApiModel):
    authority: Literal["diagnostic"] = "diagnostic"
    state: WorkerRuntimeState
    worker_id: OperationalId | None = None
    instance_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")] | None = None
    started_at: UtcDateTime | None = None
    last_tick_started_at: UtcDateTime | None = None
    last_tick_finished_at: UtcDateTime | None = None
    current_stage: OperationalName | None = None
    last_status: OperationalName | None = None
    poll_seconds: Annotated[float | None, Field(gt=0, le=60)] = None
    lease_seconds: Annotated[float | None, Field(gt=0, le=600)] = None
    action_path_enabled: bool | None = None
    active_instances: Annotated[int, Field(ge=0, le=8)] = 0


class AdminWorkerQueueLane(StrictApiModel):
    authority: Literal["durable"] = "durable"
    ready: Annotated[int, Field(ge=0)]
    scheduled: Annotated[int, Field(ge=0)]
    leased_live: Annotated[int, Field(ge=0)]
    expired_leases: Annotated[int, Field(ge=0)]
    retries: Annotated[int, Field(ge=0)]
    dead_letters: Annotated[int, Field(ge=0)]
    oldest_due_at: UtcDateTime | None = None
    oldest_due_age_ms: Annotated[int | None, Field(ge=0)] = None
    truncated: bool

    @classmethod
    def from_snapshot(cls, snapshot: WorkerQueueSnapshot) -> AdminWorkerQueueLane:
        return cls(
            ready=snapshot.ready,
            scheduled=snapshot.scheduled,
            leased_live=snapshot.leased_live,
            expired_leases=snapshot.expired_leases,
            retries=snapshot.retries,
            dead_letters=snapshot.dead_letters_in_window,
            oldest_due_at=snapshot.oldest_due_at,
            oldest_due_age_ms=snapshot.oldest_due_age_ms,
            truncated=any(item.truncated for item in snapshot.coverage),
        )


class AdminWorkerQueues(StrictApiModel):
    assembly_events: AdminWorkerQueueLane
    turn_candidates: AdminWorkerQueueLane
    run_launch: AdminWorkerQueueLane
    action_outbox: AdminWorkerQueueLane


class AdminWorkerActivity(StrictApiModel):
    authority: Literal["durable"] = "durable"
    ingress_accepted: Annotated[int, Field(ge=0)]
    turns_sealed: Annotated[int, Field(ge=0)]
    runs_recorded: Annotated[int, Field(ge=0)]
    commands_completed: Annotated[int, Field(ge=0)]
    replies_delivered: Annotated[int, Field(ge=0)]
    complete: bool


class AdminWorkerUsage(StrictApiModel):
    authority: Literal["durable"] = "durable"
    runs_with_usage: Annotated[int, Field(ge=0)]
    model_calls: Annotated[int, Field(ge=0)]
    model_call_ceiling: Annotated[
        int,
        Field(ge=WORKER_MODEL_CALL_CEILING, le=WORKER_MODEL_CALL_CEILING),
    ]
    max_model_calls_observed: Annotated[int, Field(ge=0)]
    model_call_ceiling_violations: Annotated[int, Field(ge=0)]
    input_tokens: Annotated[int, Field(ge=0)]
    output_tokens: Annotated[int, Field(ge=0)]
    total_tokens: Annotated[int, Field(ge=0)]
    cached_input_tokens: None = None
    cost_microunits: Annotated[int, Field(ge=0)]
    model_latency_ms: Annotated[int, Field(ge=0)]
    read_calls: Annotated[int, Field(ge=0)]
    max_parallel_reads: Annotated[int, Field(ge=0, le=4)]
    complete: bool


class AdminWorkerFailure(StrictApiModel):
    stage: OperationalName
    reason_code: ReasonCode
    observed_at: UtcDateTime
    run_id: OpaqueId | None = None
    command_id: OpaqueId | None = None


class AdminWorkerFailures(StrictApiModel):
    authority: Literal["durable"] = "durable"
    retries: Annotated[int, Field(ge=0)]
    dead_letters: Annotated[int, Field(ge=0)]
    reconciliation_required: Annotated[int, Field(ge=0)]
    recent: Annotated[tuple[AdminWorkerFailure, ...], Field(max_length=50)]
    complete: bool


class AdminWorkerTelemetry(StrictApiModel):
    """Only advertise links that are deliberately public; none are inferred here."""

    authority: Literal["diagnostic"] = "diagnostic"
    available: Literal[False] = False
    grafana_url: None = None
    logs_url: None = None
    traces_url: None = None


class AdminWorkerOperationsSnapshot(StrictApiModel):
    tenant_id: OpaqueId
    generated_at: UtcDateTime
    window: WorkerOperationsWindow
    coverage: AdminWorkerCoverage
    runtime: AdminWorkerRuntimeStatus
    queues: AdminWorkerQueues
    activity: AdminWorkerActivity
    usage: AdminWorkerUsage
    failures: AdminWorkerFailures
    telemetry: AdminWorkerTelemetry = AdminWorkerTelemetry()

    @classmethod
    def from_snapshot(
        cls,
        snapshot: WorkerOperationsSnapshot,
    ) -> AdminWorkerOperationsSnapshot:
        queues = {item.queue: item for item in snapshot.queues}
        durable_coverages = (
            *(coverage for queue in snapshot.queues for coverage in queue.coverage),
            snapshot.usage.coverage,
            *snapshot.activity.coverage,
            *snapshot.failures.coverage,
        )
        return cls(
            tenant_id=snapshot.tenant_id,
            generated_at=snapshot.generated_at,
            window=snapshot.window,
            coverage=AdminWorkerCoverage(
                scan_cap=snapshot.usage.coverage.limit,
                scanned_runs=snapshot.usage.runs_scanned,
                complete=_complete(durable_coverages),
            ),
            runtime=_runtime(snapshot),
            queues=AdminWorkerQueues(
                assembly_events=AdminWorkerQueueLane.from_snapshot(
                    queues[WorkerQueueName.ASSEMBLY_EVENTS]
                ),
                turn_candidates=AdminWorkerQueueLane.from_snapshot(
                    queues[WorkerQueueName.TURN_CANDIDATES]
                ),
                run_launch=AdminWorkerQueueLane.from_snapshot(
                    queues[WorkerQueueName.RUN_LAUNCH]
                ),
                action_outbox=AdminWorkerQueueLane.from_snapshot(
                    queues[WorkerQueueName.ACTION_OUTBOX]
                ),
            ),
            activity=AdminWorkerActivity(
                ingress_accepted=snapshot.activity.ingress_accepted,
                turns_sealed=snapshot.activity.turns_sealed,
                runs_recorded=snapshot.activity.runs_recorded,
                commands_completed=snapshot.activity.completed_commands,
                replies_delivered=snapshot.activity.delivered_replies,
                complete=_complete(snapshot.activity.coverage),
            ),
            usage=AdminWorkerUsage(
                runs_with_usage=snapshot.usage.runs_with_usage,
                model_calls=snapshot.usage.model_calls,
                model_call_ceiling=snapshot.usage.model_call_ceiling,
                max_model_calls_observed=snapshot.usage.max_model_calls_observed,
                model_call_ceiling_violations=(
                    snapshot.usage.model_call_ceiling_violations
                ),
                input_tokens=snapshot.usage.input_tokens,
                output_tokens=snapshot.usage.output_tokens,
                total_tokens=snapshot.usage.total_tokens,
                cost_microunits=snapshot.usage.cost_microunits,
                model_latency_ms=snapshot.usage.model_latency_ms,
                read_calls=snapshot.usage.read_calls,
                max_parallel_reads=snapshot.usage.max_parallel_reads_observed,
                complete=not snapshot.usage.coverage.truncated,
            ),
            failures=AdminWorkerFailures(
                retries=snapshot.failures.retrying_now,
                dead_letters=snapshot.failures.dead_letters_in_window,
                reconciliation_required=(
                    snapshot.failures.reconciliation_required_in_window
                ),
                recent=tuple(
                    AdminWorkerFailure(
                        stage=item.stage.value,
                        reason_code=item.reason_code,
                        observed_at=item.observed_at,
                        run_id=item.run_id,
                        command_id=item.command_id,
                    )
                    for item in snapshot.failures.recent
                ),
                complete=_complete(snapshot.failures.coverage),
            ),
        )


def _runtime(snapshot: WorkerOperationsSnapshot) -> AdminWorkerRuntimeStatus:
    primary = snapshot.runtime.instances[0] if snapshot.runtime.instances else None
    return AdminWorkerRuntimeStatus(
        state=snapshot.runtime.state,
        worker_id=primary.worker_id if primary is not None else None,
        instance_id=primary.instance_id if primary is not None else None,
        started_at=primary.started_at if primary is not None else None,
        last_tick_started_at=(
            primary.last_tick_started_at if primary is not None else None
        ),
        last_tick_finished_at=(
            primary.last_tick_finished_at if primary is not None else None
        ),
        current_stage=primary.current_stage if primary is not None else None,
        last_status=primary.last_status if primary is not None else None,
        poll_seconds=primary.poll_seconds if primary is not None else None,
        lease_seconds=primary.lease_seconds if primary is not None else None,
        action_path_enabled=(
            primary.action_path_enabled if primary is not None else None
        ),
        active_instances=sum(
            item.state in {WorkerRuntimeState.ONLINE, WorkerRuntimeState.BUSY}
            for item in snapshot.runtime.instances
        ),
    )


def _complete(coverage: tuple[WorkerScanCoverage, ...]) -> bool:
    return not any(item.truncated for item in coverage)
