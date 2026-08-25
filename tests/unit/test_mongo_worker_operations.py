from __future__ import annotations

import unittest
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from intent_platform.application.worker_operations import (
    WorkerHeartbeatState,
    WorkerOperationsRepositoryError,
    WorkerQueueName,
    WorkerRuntimeHeartbeat,
)
from intent_platform.storage.mongo_worker_operations import (
    MongoWorkerHeartbeatSink,
    MongoWorkerOperationsRepository,
)
from intent_platform.storage.worker_operations_models import (
    heartbeat_from_document,
    heartbeat_to_document,
)

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(hours=1)
TENANT = "tenant-a"


class _Cursor:
    def __init__(self, documents: Iterable[Mapping[str, Any]]) -> None:
        self.documents = list(documents)
        self.sort_spec: list[tuple[str, int]] = []
        self.limit_value: int | None = None

    def sort(self, spec: list[tuple[str, int]]) -> _Cursor:
        self.sort_spec = spec
        return self

    def limit(self, value: int) -> _Cursor:
        self.limit_value = value
        self.documents = self.documents[:value]
        return self

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self.documents)


class _ScriptedCollection:
    def __init__(self, *responses: Iterable[Mapping[str, Any]]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[dict[str, object], dict[str, int], _Cursor]] = []
        self.replacements: list[tuple[dict[str, object], dict[str, object], bool]] = []

    def find(
        self,
        query: dict[str, object],
        projection: dict[str, int],
    ) -> _Cursor:
        if not self.responses:
            raise AssertionError("unexpected find call")
        cursor = _Cursor(self.responses.pop(0))
        self.calls.append((query, projection, cursor))
        return cursor

    def replace_one(
        self,
        query: dict[str, object],
        document: dict[str, object],
        *,
        upsert: bool,
    ) -> None:
        self.replacements.append((query, document, upsert))


def _heartbeat() -> WorkerRuntimeHeartbeat:
    return WorkerRuntimeHeartbeat(
        tenant_id=TENANT,
        worker_id="worker-1",
        instance_id="a" * 32,
        environment="local",
        state=WorkerHeartbeatState.RUNNING,
        started_at=NOW - timedelta(minutes=5),
        updated_at=NOW,
        expires_at=NOW + timedelta(minutes=10),
        poll_seconds=0.5,
        lease_seconds=30,
        action_path_enabled=True,
        last_status="idle",
    )


def _database() -> dict[str, _ScriptedCollection]:
    return {
        "worker_runtime_states": _ScriptedCollection(
            (heartbeat_to_document(_heartbeat()),)
        ),
        "assembly_events": _ScriptedCollection(
            (
                {
                    "tenant_id": TENANT,
                    "status": "pending",
                    "due_at": NOW - timedelta(seconds=4),
                    "lease_until": None,
                    "attempt_count": 2,
                    "updated_at": NOW - timedelta(seconds=3),
                },
            ),
            (),
            (
                {
                    "tenant_id": TENANT,
                    "created_at": NOW - timedelta(minutes=3),
                },
            ),
        ),
        "turn_candidates": _ScriptedCollection(
            (
                {
                    "tenant_id": TENANT,
                    "available_at": NOW + timedelta(seconds=2),
                    "lease_until": None,
                    "updated_at": NOW,
                },
            )
        ),
        "turn_snapshots": _ScriptedCollection(
            (
                {
                    "tenant_id": TENANT,
                    "available_at": NOW - timedelta(seconds=5),
                    "lease_until": NOW - timedelta(seconds=1),
                    "attempt_count": 1,
                    "last_reason_code": None,
                    "closed_at": NOW - timedelta(seconds=6),
                },
            ),
            (),
            (
                {
                    "tenant_id": TENANT,
                    "closed_at": NOW - timedelta(minutes=2),
                },
            ),
        ),
        "action_commands": _ScriptedCollection(
            (
                {
                    "tenant_id": TENANT,
                    "run_id": "run-live",
                    "command_id": "command-live",
                    "status": "leased",
                    "available_at": NOW - timedelta(seconds=2),
                    "lease_until": NOW + timedelta(seconds=20),
                    "attempt_count": 1,
                    "last_reason_code": None,
                    "updated_at": NOW,
                },
            ),
            (
                {
                    "tenant_id": TENANT,
                    "run_id": "run-dead",
                    "command_id": "command-dead",
                    "status": "dead_letter",
                    "last_reason_code": "retry_budget_exhausted",
                    "updated_at": NOW - timedelta(minutes=1),
                },
            ),
            (
                {
                    "tenant_id": TENANT,
                    "run_id": "delivery-run",
                    "command_id": "delivery-command",
                    "status": "completed",
                    "updated_at": NOW - timedelta(seconds=1),
                    "command": {"action": "store_reply"},
                },
            ),
        ),
        "runs": _ScriptedCollection(
            (
                {
                    "tenant_id": TENANT,
                    "run_id": "run-1",
                    "created_at": NOW - timedelta(minutes=2),
                    "audit": {
                        "disposition": "enqueued",
                        "understanding": {
                            "model_calls_used": 1,
                            "usage": {
                                "input_tokens": 120,
                                "output_tokens": 30,
                                "total_tokens": 150,
                                "latency_ms": 80,
                                "cost_microunits": 45,
                                "max_parallel_reads_observed": 2,
                            },
                        },
                        "reads": ({"call_id": "call-1"}, {"call_id": "call-2"}),
                    },
                },
            )
        ),
        "execution_receipts": _ScriptedCollection(
            (
                {
                    "tenant_id": TENANT,
                    "run_id": "delivery-run",
                    "command_id": "delivery-command",
                    "receipt_id": "receipt-1",
                    "created_at": NOW,
                    "receipt": {
                        "status": "completed",
                        "result_code": "reply_stored",
                        "reconciliation_required": False,
                    },
                },
            )
        ),
    }


class MongoWorkerOperationsTests(unittest.TestCase):
    def test_heartbeat_codec_round_trips_the_mongo_string_state(self) -> None:
        heartbeat = _heartbeat()

        document = heartbeat_to_document(heartbeat)

        self.assertIs(type(document["state"]), str)
        self.assertEqual("running", document["state"])
        self.assertEqual(heartbeat, heartbeat_from_document(document))

    def test_heartbeat_codec_rejects_unknown_or_non_string_states(self) -> None:
        for invalid_state in ("paused", 1):
            with self.subTest(state=invalid_state):
                document = heartbeat_to_document(_heartbeat())
                document["state"] = invalid_state

                with self.assertRaises((TypeError, ValueError)):
                    heartbeat_from_document(document)

    def test_snapshot_projects_bounded_durable_load_usage_and_failures(self) -> None:
        database = _database()
        result = MongoWorkerOperationsRepository(database, tenant_id=TENANT).snapshot(
            now=NOW,
            since=SINCE,
            scan_limit=10,
            recent_failure_limit=10,
            heartbeat_limit=4,
        )

        queues = {item.queue: item for item in result.queues}
        self.assertEqual(1, queues[WorkerQueueName.ASSEMBLY_EVENTS].ready)
        self.assertEqual(1, queues[WorkerQueueName.ASSEMBLY_EVENTS].retries)
        self.assertEqual(1, queues[WorkerQueueName.TURN_CANDIDATES].scheduled)
        self.assertEqual(1, queues[WorkerQueueName.RUN_LAUNCH].expired_leases)
        self.assertEqual(1, queues[WorkerQueueName.ACTION_OUTBOX].leased_live)
        self.assertEqual(1, queues[WorkerQueueName.ACTION_OUTBOX].dead_letters_in_window)
        self.assertEqual(150, result.usage.total_tokens)
        self.assertEqual(2, result.usage.model_call_ceiling)
        self.assertEqual(1, result.usage.max_model_calls_observed)
        self.assertEqual(0, result.usage.model_call_ceiling_violations)
        self.assertEqual(2, result.usage.read_calls)
        self.assertEqual(45, result.usage.cost_microunits)
        self.assertIsNone(result.usage.cached_input_tokens)
        self.assertEqual(1, result.activity.ingress_accepted)
        self.assertEqual(1, result.activity.turns_sealed)
        self.assertEqual(1, result.activity.enqueued_action_runs)
        self.assertEqual(1, result.activity.completed_commands)
        self.assertEqual(1, result.activity.delivered_replies)
        self.assertEqual(1, result.failures.retrying_now)
        self.assertEqual(1, result.failures.dead_letters_in_window)
        self.assertEqual(
            ["assembly_event_retried", "retry_budget_exhausted"],
            [item.reason_code for item in result.failures.recent],
        )

        run_query, run_projection, _ = database["runs"].calls[0]
        self.assertEqual(TENANT, run_query["tenant_id"])
        projected = " ".join(run_projection)
        for forbidden in ("raw_input", "response_text", "email", "arguments"):
            self.assertNotIn(forbidden, projected)

    def test_every_scan_is_capped_and_reports_lower_bounds(self) -> None:
        database = _database()
        database["assembly_events"].responses[0] = (
            {
                "tenant_id": TENANT,
                "status": "pending",
                "due_at": NOW,
                "lease_until": None,
                "attempt_count": 0,
                "updated_at": NOW,
            },
        ) * 3
        result = MongoWorkerOperationsRepository(database, tenant_id=TENANT).snapshot(
            now=NOW,
            since=SINCE,
            scan_limit=2,
            recent_failure_limit=2,
            heartbeat_limit=1,
        )

        assembly = result.queues[0]
        self.assertEqual(2, assembly.ready)
        self.assertTrue(assembly.counts_are_lower_bounds)
        self.assertTrue(assembly.coverage[0].truncated)
        self.assertEqual(2, assembly.coverage[0].scanned)
        self.assertEqual(3, database["assembly_events"].calls[0][2].limit_value)

    def test_cross_tenant_or_invalid_token_totals_fail_closed(self) -> None:
        database = _database()
        database["runs"].responses[0][0]["tenant_id"] = "tenant-b"  # type: ignore[index]
        with self.assertRaises(WorkerOperationsRepositoryError):
            MongoWorkerOperationsRepository(database, tenant_id=TENANT).snapshot(
                now=NOW,
                since=SINCE,
                scan_limit=10,
                recent_failure_limit=10,
                heartbeat_limit=4,
            )

        database = _database()
        usage = database["runs"].responses[0][0]["audit"]["understanding"]["usage"]  # type: ignore[index]
        usage["total_tokens"] = 149
        with self.assertRaises(WorkerOperationsRepositoryError):
            MongoWorkerOperationsRepository(database, tenant_id=TENANT).snapshot(
                now=NOW,
                since=SINCE,
                scan_limit=10,
                recent_failure_limit=10,
                heartbeat_limit=4,
            )

    def test_snapshot_surfaces_model_call_ceiling_violations(self) -> None:
        database = _database()
        understanding = database["runs"].responses[0][0]["audit"]["understanding"]  # type: ignore[index]
        understanding["model_calls_used"] = 3

        result = MongoWorkerOperationsRepository(database, tenant_id=TENANT).snapshot(
            now=NOW,
            since=SINCE,
            scan_limit=10,
            recent_failure_limit=10,
            heartbeat_limit=4,
        )

        self.assertEqual(3, result.usage.model_calls)
        self.assertEqual(2, result.usage.model_call_ceiling)
        self.assertEqual(3, result.usage.max_model_calls_observed)
        self.assertEqual(1, result.usage.model_call_ceiling_violations)

    def test_heartbeat_sink_uses_exact_tenant_worker_instance_key(self) -> None:
        collection = _ScriptedCollection()
        heartbeat = _heartbeat()

        MongoWorkerHeartbeatSink(collection).write(heartbeat)

        self.assertEqual(1, len(collection.replacements))
        query, document, upsert = collection.replacements[0]
        self.assertEqual(
            {
                "tenant_id": TENANT,
                "worker_id": "worker-1",
                "instance_id": "a" * 32,
            },
            query,
        )
        self.assertTrue(upsert)
        self.assertNotIn("mongo_uri", document)
        self.assertNotIn("api_key", document)


if __name__ == "__main__":
    unittest.main()
