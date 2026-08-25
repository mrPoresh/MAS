from __future__ import annotations

import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from intent_platform.application.worker_operations import (
    WORKER_OPERATIONS_HEARTBEAT_LIMIT,
    WORKER_OPERATIONS_RECENT_FAILURE_LIMIT,
    WORKER_OPERATIONS_SCAN_LIMIT,
    WorkerActivitySummary,
    WorkerFailuresSummary,
    WorkerHeartbeatState,
    WorkerOperationsApplicationService,
    WorkerOperationsRepositorySnapshot,
    WorkerOperationsUnavailable,
    WorkerQueueName,
    WorkerQueueSnapshot,
    WorkerRuntimeHeartbeat,
    WorkerRuntimeState,
    WorkerScanCoverage,
    WorkerUsageSummary,
)
from pydantic import ValidationError

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
TENANT = "tenant-a"


def _coverage(source: str = "test.source") -> WorkerScanCoverage:
    return WorkerScanCoverage(source=source, scanned=0, limit=5_000)


def _heartbeat(
    *,
    instance_id: str = "a" * 32,
    worker_id: str = "worker-1",
    updated_at: datetime = NOW,
    current_stage: str | None = None,
    state: WorkerHeartbeatState = WorkerHeartbeatState.RUNNING,
) -> WorkerRuntimeHeartbeat:
    return WorkerRuntimeHeartbeat(
        tenant_id=TENANT,
        worker_id=worker_id,
        instance_id=instance_id,
        environment="local",
        state=state,
        started_at=NOW - timedelta(minutes=5),
        updated_at=updated_at,
        expires_at=updated_at + timedelta(minutes=10),
        poll_seconds=0.5,
        lease_seconds=30,
        action_path_enabled=True,
        current_stage=current_stage,
        last_status="idle",
        last_tick_started_at=updated_at,
        last_tick_finished_at=None if current_stage else updated_at,
        reason_code=(
            None
            if state == WorkerHeartbeatState.RUNNING
            else "worker_stopped"
        ),
    )


def _queues() -> tuple[WorkerQueueSnapshot, ...]:
    return tuple(
        WorkerQueueSnapshot(
            queue=queue,
            coverage=(_coverage(f"{queue.value}.active"),),
        )
        for queue in WorkerQueueName
    )


def _stored(
    heartbeats: tuple[WorkerRuntimeHeartbeat, ...] = (),
    *,
    tenant_id: str = TENANT,
) -> WorkerOperationsRepositorySnapshot:
    run_coverage = _coverage("runs.usage")
    command_coverage = _coverage("action_commands.history")
    receipt_coverage = _coverage("execution_receipts.history")
    return WorkerOperationsRepositorySnapshot(
        tenant_id=tenant_id,
        heartbeats=heartbeats,
        heartbeat_coverage=_coverage("worker_runtime_states"),
        queues=_queues(),
        usage=WorkerUsageSummary(coverage=run_coverage),
        activity=WorkerActivitySummary(
            coverage=(run_coverage, command_coverage, receipt_coverage)
        ),
        failures=WorkerFailuresSummary(coverage=(receipt_coverage,)),
    )


class _Repository:
    def __init__(
        self,
        stored: WorkerOperationsRepositorySnapshot,
        *,
        tenant_id: str = TENANT,
    ) -> None:
        self.tenant_id = tenant_id
        self.stored = stored
        self.calls: list[tuple[datetime, datetime, int, int, int]] = []

    def snapshot(
        self,
        *,
        now: datetime,
        since: datetime,
        scan_limit: int,
        recent_failure_limit: int,
        heartbeat_limit: int,
    ) -> WorkerOperationsRepositorySnapshot:
        self.calls.append(
            (now, since, scan_limit, recent_failure_limit, heartbeat_limit)
        )
        return self.stored


def _repository_factory(
    repository: _Repository,
) -> Callable[[str], _Repository]:
    def build(tenant_id: str) -> _Repository:
        del tenant_id
        return repository

    return build


class WorkerOperationsServiceTests(unittest.TestCase):
    def test_snapshot_is_tenant_scoped_bounded_and_marks_busy_runtime(self) -> None:
        repository = _Repository(_stored((_heartbeat(current_stage="launch"),)))
        service = WorkerOperationsApplicationService(
            repository_factory=lambda tenant_id: repository
        )

        result = service.get_snapshot(tenant_id=TENANT, window="1h", now=NOW)

        self.assertEqual(TENANT, result.tenant_id)
        self.assertEqual(WorkerRuntimeState.BUSY, result.runtime.state)
        self.assertEqual("launch", result.runtime.instances[0].current_stage)
        self.assertEqual(tuple(WorkerQueueName), tuple(item.queue for item in result.queues))
        self.assertEqual(
            [
                (
                    NOW,
                    NOW - timedelta(hours=1),
                    WORKER_OPERATIONS_SCAN_LIMIT,
                    WORKER_OPERATIONS_RECENT_FAILURE_LIMIT,
                    WORKER_OPERATIONS_HEARTBEAT_LIMIT,
                )
            ],
            repository.calls,
        )

    def test_runtime_distinguishes_unknown_stale_stopped_and_conflict(self) -> None:
        cases = (
            ((), WorkerRuntimeState.UNKNOWN),
            (
                (_heartbeat(updated_at=NOW - timedelta(minutes=1)),),
                WorkerRuntimeState.STALE,
            ),
            (
                (_heartbeat(state=WorkerHeartbeatState.STOPPED),),
                WorkerRuntimeState.STOPPED,
            ),
            (
                (
                    _heartbeat(instance_id="a" * 32),
                    _heartbeat(instance_id="b" * 32),
                ),
                WorkerRuntimeState.INSTANCE_CONFLICT,
            ),
        )
        for heartbeats, expected in cases:
            with self.subTest(expected=expected):
                repository = _Repository(_stored(heartbeats))
                result = WorkerOperationsApplicationService(
                    repository_factory=_repository_factory(repository)
                ).get_snapshot(tenant_id=TENANT, window="15m", now=NOW)
                self.assertEqual(expected, result.runtime.state)

    def test_repository_or_projection_crossing_tenant_fails_closed(self) -> None:
        for repository in (
            _Repository(_stored(), tenant_id="tenant-b"),
            _Repository(_stored(tenant_id="tenant-b")),
        ):
            with self.subTest(repository_tenant=repository.tenant_id):
                service = WorkerOperationsApplicationService(
                    repository_factory=_repository_factory(repository)
                )
                with self.assertRaises(WorkerOperationsUnavailable):
                    service.get_snapshot(tenant_id=TENANT, window="24h", now=NOW)

    def test_strict_coverage_and_token_accounting_reject_contradictions(self) -> None:
        with self.assertRaises(ValidationError):
            WorkerScanCoverage(
                source="runs.usage",
                scanned=9,
                limit=10,
                truncated=True,
            )
        with self.assertRaises(ValidationError):
            WorkerUsageSummary(
                runs_scanned=1,
                runs_with_usage=1,
                input_tokens=3,
                output_tokens=2,
                total_tokens=4,
                coverage=_coverage("runs.usage"),
            )
        with self.assertRaises(ValidationError):
            WorkerUsageSummary(
                runs_scanned=1,
                runs_with_usage=1,
                model_calls=3,
                max_model_calls_observed=3,
                model_call_ceiling_violations=0,
                coverage=_coverage("runs.usage"),
            )
        with self.assertRaises(ValidationError):
            WorkerUsageSummary(
                runs_scanned=1,
                runs_with_usage=1,
                model_calls=2,
                max_model_calls_observed=2,
                model_call_ceiling_violations=1,
                coverage=_coverage("runs.usage"),
            )

    def test_terminal_heartbeat_requires_safe_reason_and_no_busy_stage(self) -> None:
        payload = _heartbeat(state=WorkerHeartbeatState.STOPPED).model_dump()
        payload["current_stage"] = "execute"
        with self.assertRaises(ValidationError):
            WorkerRuntimeHeartbeat.model_validate(payload, strict=True)


if __name__ == "__main__":
    unittest.main()
