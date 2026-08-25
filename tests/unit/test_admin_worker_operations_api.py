from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.worker_operations import (
    WorkerActivitySummary,
    WorkerFailureEvent,
    WorkerFailureKind,
    WorkerFailuresSummary,
    WorkerFailureStage,
    WorkerOperationsApplicationService,
    WorkerOperationsSnapshot,
    WorkerOperationsUnavailable,
    WorkerOperationsWindow,
    WorkerQueueName,
    WorkerQueueSnapshot,
    WorkerRuntimeDiagnostic,
    WorkerRuntimeInstance,
    WorkerRuntimeState,
    WorkerScanCoverage,
    WorkerUsageSummary,
)

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
TOKEN = "worker-operations-test-token-at-least-32-characters"


def _coverage(
    source: str,
    *,
    scanned: int = 1,
    limit: int = 5_000,
    truncated: bool = False,
) -> WorkerScanCoverage:
    return WorkerScanCoverage(
        source=source,
        scanned=scanned,
        limit=limit,
        truncated=truncated,
    )


def _snapshot(
    tenant_id: str,
    window: WorkerOperationsWindow,
) -> WorkerOperationsSnapshot:
    runtime_coverage = _coverage("worker_runtime_states", limit=8)
    usage_coverage = _coverage("runs.usage", scanned=2)
    activity_coverage = (
        _coverage("assembly_events.history", scanned=3),
        _coverage("turn_snapshots.history", scanned=2),
        usage_coverage,
        _coverage("action_commands.history"),
        _coverage("execution_receipts.history"),
    )
    queues = tuple(
        WorkerQueueSnapshot(
            queue=queue,
            ready=2 if queue == WorkerQueueName.ASSEMBLY_EVENTS else 0,
            dead_letters_in_window=(
                1 if queue == WorkerQueueName.ACTION_OUTBOX else 0
            ),
            coverage=(_coverage(f"{queue.value}.active"),),
        )
        for queue in WorkerQueueName
    )
    return WorkerOperationsSnapshot(
        tenant_id=tenant_id,
        generated_at=NOW,
        window=window,
        runtime=WorkerRuntimeDiagnostic(
            state=WorkerRuntimeState.BUSY,
            instances=(
                WorkerRuntimeInstance(
                    worker_id="worker-1",
                    instance_id="a" * 32,
                    state=WorkerRuntimeState.BUSY,
                    started_at=NOW - timedelta(minutes=5),
                    last_observed_at=NOW,
                    current_stage="launch",
                    last_status="idle",
                    last_tick_started_at=NOW,
                    poll_seconds=0.5,
                    lease_seconds=30,
                    action_path_enabled=True,
                ),
            ),
            coverage=runtime_coverage,
        ),
        queues=queues,
        usage=WorkerUsageSummary(
            runs_scanned=2,
            runs_with_usage=1,
            records_missing_usage=1,
            model_calls=3,
            max_model_calls_observed=3,
            model_call_ceiling_violations=1,
            read_calls=2,
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            cost_microunits=4,
            model_latency_ms=80,
            max_parallel_reads_observed=2,
            coverage=usage_coverage,
        ),
        activity=WorkerActivitySummary(
            ingress_accepted=3,
            turns_sealed=2,
            runs_recorded=2,
            completed_commands=1,
            delivered_replies=1,
            coverage=activity_coverage,
        ),
        failures=WorkerFailuresSummary(
            retrying_now=1,
            dead_letters_in_window=1,
            recent=(
                WorkerFailureEvent(
                    stage=WorkerFailureStage.EXECUTE,
                    kind=WorkerFailureKind.DEAD_LETTER,
                    reason_code="retry_budget_exhausted",
                    observed_at=NOW,
                    run_id="run-1",
                    command_id="command-1",
                ),
            ),
            coverage=(_coverage("action_outbox.dead"),),
        ),
    )


class _Service(WorkerOperationsApplicationService):
    def __init__(self) -> None:
        self.calls: list[tuple[str, WorkerOperationsWindow, datetime]] = []
        self.error: Exception | None = None

    def get_snapshot(
        self,
        *,
        tenant_id: str,
        window: WorkerOperationsWindow,
        now: datetime,
    ) -> WorkerOperationsSnapshot:
        self.calls.append((tenant_id, window, now))
        if self.error is not None:
            raise self.error
        return _snapshot(tenant_id, window)


def _settings() -> AppSettings:
    return AppSettings.model_validate(
        {
            "env": RuntimeEnvironment.TEST,
            "tenants": ("tenant-a", "tenant-b"),
            "local_ingress_token": TOKEN,
        }
    )


class AdminWorkerOperationsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _Service()
        self.app = create_app(
            settings=_settings(),
            worker_operations_service=self.service,
            clock=lambda: NOW,
        )
        self.client = TestClient(
            self.app,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        )

    def tearDown(self) -> None:
        self.client.close()

    def test_snapshot_uses_authenticated_tenant_and_maps_bounded_contract(self) -> None:
        response = self.client.get(
            "/v1/admin/operations/worker",
            params={"window": "15m"},
        )

        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual([("tenant-a", "15m", NOW)], self.service.calls)
        body = response.json()
        self.assertEqual("tenant-a", body["tenant_id"])
        self.assertEqual("busy", body["runtime"]["state"])
        self.assertEqual("launch", body["runtime"]["current_stage"])
        self.assertEqual(2, body["queues"]["assembly_events"]["ready"])
        self.assertEqual(1, body["queues"]["action_outbox"]["dead_letters"])
        self.assertEqual(15, body["usage"]["total_tokens"])
        self.assertEqual(80, body["usage"]["model_latency_ms"])
        self.assertEqual(2, body["usage"]["model_call_ceiling"])
        self.assertEqual(3, body["usage"]["max_model_calls_observed"])
        self.assertEqual(1, body["usage"]["model_call_ceiling_violations"])
        self.assertEqual(3, body["activity"]["ingress_accepted"])
        self.assertEqual("retry_budget_exhausted", body["failures"]["recent"][0]["reason_code"])
        self.assertFalse(body["telemetry"]["available"])
        serialized = response.text
        for forbidden in ("mongo_uri", "api_key", "raw_input", "response_text", "email"):
            self.assertNotIn(forbidden, serialized)

    def test_default_window_is_one_hour_and_client_cannot_supply_tenant(self) -> None:
        response = self.client.get(
            "/v1/admin/operations/worker",
            params={"tenant_id": "tenant-b"},
        )

        self.assertEqual(422, response.status_code)
        self.assertEqual([], self.service.calls)

        response = self.client.get("/v1/admin/operations/worker")
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(("tenant-a", "1h", NOW), self.service.calls[0])

    def test_invalid_window_is_rejected_before_service(self) -> None:
        response = self.client.get(
            "/v1/admin/operations/worker",
            params={"window": "7d"},
        )

        self.assertEqual(422, response.status_code)
        self.assertEqual("request_validation_failed", response.json()["code"])
        self.assertEqual([], self.service.calls)

    def test_authentication_is_required(self) -> None:
        with TestClient(
            self.app,
            headers={"X-MAS-Tenant-ID": "tenant-a"},
        ) as client:
            response = client.get("/v1/admin/operations/worker")

        self.assertEqual(401, response.status_code)
        self.assertEqual("unauthorized", response.json()["code"])

    def test_storage_failure_is_sanitized(self) -> None:
        self.service.error = WorkerOperationsUnavailable(
            "mongodb://secret-user:secret-password@provider"
        )

        response = self.client.get("/v1/admin/operations/worker")

        self.assertEqual(503, response.status_code)
        self.assertEqual("worker_operations_unavailable", response.json()["code"])
        self.assertNotIn("secret", response.text)


if __name__ == "__main__":
    unittest.main()
