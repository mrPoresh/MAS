from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from threading import RLock
from typing import Any

from intent_platform.application.model_gateway import ModelCallBudgetExceeded
from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.context import RunContext
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.storage.errors import InvalidLookupKey, TenantScopeMismatch
from intent_platform.storage.mongo_run_budget import (
    MongoRunBudget,
    ReadUsageBudgetExceeded,
    RunBudgetContractError,
    RunBudgetNotInitialized,
    RunBudgetScopeMismatch,
    RunBudgetStorageError,
)

from tests.unit.factories import NOW, context


class DuplicateKeyError(RuntimeError):
    code = 11000


class FakeCollection:
    """Small atomic PyMongo double for the exact CAS operations under test."""

    def __init__(self) -> None:
        self.documents: list[dict[str, object]] = []
        self.find_calls = 0
        self.cas_calls = 0
        self.fail_cas_attempts = 0
        self.find_error: Exception | None = None
        self.cas_error: Exception | None = None
        self._lock = RLock()

    def insert_one(self, document: dict[str, object]) -> object:
        with self._lock:
            if any(
                existing.get("tenant_id") == document.get("tenant_id")
                and existing.get("run_id") == document.get("run_id")
                for existing in self.documents
            ):
                raise DuplicateKeyError()
            self.documents.append(deepcopy(document))
            return object()

    def find_one(self, query: dict[str, object]) -> dict[str, object] | None:
        with self._lock:
            self.find_calls += 1
            if self.find_error is not None:
                raise self.find_error
            document = next(
                (
                    item
                    for item in self.documents
                    if all(item.get(key) == value for key, value in query.items())
                ),
                None,
            )
            return None if document is None else deepcopy(document)

    def find_one_and_update(
        self,
        query: dict[str, object],
        update: dict[str, object],
        **kwargs: object,
    ) -> dict[str, object] | None:
        del kwargs
        with self._lock:
            self.cas_calls += 1
            if self.cas_error is not None:
                raise self.cas_error
            if self.fail_cas_attempts:
                self.fail_cas_attempts -= 1
                return None
            index = next(
                (
                    position
                    for position, item in enumerate(self.documents)
                    if all(item.get(key) == value for key, value in query.items())
                ),
                None,
            )
            if index is None:
                return None
            document = self.documents[index]
            pushes = _document(update.get("$push"))
            for field_name, value in pushes.items():
                array = document.get(field_name)
                if not isinstance(array, list):
                    raise TypeError("fake $push target is not an array")
                array.append(deepcopy(value))
            increments = _document(update.get("$inc"))
            for field_name, value in increments.items():
                current = document.get(field_name)
                if type(current) is not int or type(value) is not int:
                    raise TypeError("fake $inc requires integers")
                document[field_name] = current + value
            maxima = _document(update.get("$max"))
            for field_name, value in maxima.items():
                current = document.get(field_name)
                if current is None or current < value:
                    document[field_name] = value
            return deepcopy(document)


def _document(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("fake update operator must contain a document")
    return value


def limited_context(
    *,
    tenant_id: str = "tenant-a",
    run_id: str = "run-1",
    max_model_calls: int = 2,
    max_read_calls: int = 4,
    max_parallel_reads: int = 4,
) -> RunContext:
    base = context(tenant_id=tenant_id)
    limits = base.limits.model_copy(
        update={
            "max_model_calls": max_model_calls,
            "max_read_tool_calls": max_read_calls,
            "max_parallel_read_tools": max_parallel_reads,
        }
    )
    return base.model_copy(update={"run_id": run_id, "limits": limits})


class MongoRunBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.collection = FakeCollection()
        self.adapter = MongoRunBudget(self.collection, tenant_id="tenant-a")
        self.context = limited_context()

    def initialize(self) -> None:
        self.adapter.initialize_run(self.context, NOW)

    def reserve_model(self, attempt_id: object, *, offset: int = 0) -> object:
        return self.adapter.reserve_call(
            tenant_id="tenant-a",
            run_id="run-1",
            attempt_id=attempt_id,  # type: ignore[arg-type]
            max_calls=2,
            reserved_at=NOW + timedelta(seconds=offset),
        )

    def test_initialize_is_idempotent_only_for_the_exact_context(self) -> None:
        self.initialize()
        self.adapter.initialize_run(self.context, NOW + timedelta(seconds=5))
        self.assertEqual(1, len(self.collection.documents))
        document = self.collection.documents[0]
        self.assertEqual("tenant-a", document["tenant_id"])
        self.assertEqual("run-1", document["run_id"])
        self.assertEqual("conversation-1", document["conversation_id"])
        self.assertEqual("turn-1", document["turn_id"])
        self.assertEqual(fingerprint_text("turn"), document["turn_fingerprint"])

        changed_context = self.context.model_copy(update={"turn_id": "turn-2"})
        with self.assertRaises(RunBudgetScopeMismatch):
            self.adapter.initialize_run(changed_context, NOW)

    def test_model_reservation_is_append_only_replayable_and_bounded(self) -> None:
        self.initialize()

        first = self.reserve_model("attempt-1")
        replay = self.reserve_model("attempt-1", offset=30)
        second = self.reserve_model("attempt-2", offset=1)

        self.assertEqual(1, first.call_number)  # type: ignore[attr-defined]
        self.assertFalse(first.replayed)  # type: ignore[attr-defined]
        self.assertEqual(first.reserved_at, replay.reserved_at)  # type: ignore[attr-defined]
        self.assertTrue(replay.replayed)  # type: ignore[attr-defined]
        self.assertEqual(2, second.call_number)  # type: ignore[attr-defined]
        with self.assertRaises(ModelCallBudgetExceeded):
            self.reserve_model("attempt-3")
        self.assertEqual(
            2,
            self.adapter.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )
        records = self.collection.documents[0]["model_call_reservations"]
        self.assertEqual(2, len(records))  # type: ignore[arg-type]

    def test_reservations_fail_closed_before_initialization_or_limit_mismatch(self) -> None:
        with self.assertRaises(RunBudgetNotInitialized):
            self.reserve_model("attempt-1")

        self.initialize()
        with self.assertRaises(RunBudgetScopeMismatch):
            self.adapter.reserve_call(
                tenant_id="tenant-a",
                run_id="run-1",
                attempt_id="attempt-1",
                max_calls=1,
                reserved_at=NOW,
            )

    def test_concurrent_model_reservations_cannot_admit_a_third_call(self) -> None:
        self.initialize()

        def reserve(attempt: str) -> str:
            try:
                self.reserve_model(attempt)
            except ModelCallBudgetExceeded:
                return "rejected"
            return "reserved"

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = tuple(pool.map(reserve, ("attempt-1", "attempt-2", "attempt-3")))

        self.assertEqual(2, results.count("reserved"))
        self.assertEqual(1, results.count("rejected"))
        records = self.collection.documents[0]["model_call_reservations"]
        self.assertEqual(2, len(records))  # type: ignore[arg-type]

    def test_cas_contention_reloads_valid_state_and_retries(self) -> None:
        self.initialize()
        self.collection.fail_cas_attempts = 1

        reservation = self.reserve_model("attempt-1")

        self.assertEqual(1, reservation.call_number)  # type: ignore[attr-defined]
        self.assertEqual(2, self.collection.cas_calls)

    def test_read_reservations_return_cumulative_usage_and_exact_replay(self) -> None:
        self.initialize()
        self.reserve_model("attempt-1")
        first_key = fingerprint_text("read-plan-1")
        second_key = fingerprint_text("read-plan-2")

        first = self.adapter.reserve_reads(
            self.context,
            reservation_key=first_key,
            read_tool_calls=2,
            parallel_reads_observed=2,
        )
        second = self.adapter.reserve_reads(
            self.context,
            reservation_key=second_key,
            read_tool_calls=1,
            parallel_reads_observed=1,
        )
        replay = self.adapter.reserve_reads(
            self.context,
            reservation_key=first_key,
            read_tool_calls=2,
            parallel_reads_observed=2,
        )

        self.assertEqual(1, first.usage.model_calls)
        self.assertEqual(2, first.usage.read_tool_calls)
        self.assertEqual(3, second.usage.read_tool_calls)
        self.assertEqual(2, second.usage.max_parallel_reads_observed)
        self.assertTrue(replay.replayed)
        self.assertEqual(second.usage, replay.usage)
        with self.assertRaises(RunBudgetContractError):
            self.adapter.reserve_reads(
                self.context,
                reservation_key=first_key,
                read_tool_calls=1,
                parallel_reads_observed=1,
            )
        with self.assertRaises(ReadUsageBudgetExceeded):
            self.adapter.reserve_reads(
                self.context,
                reservation_key=fingerprint_text("read-plan-3"),
                read_tool_calls=2,
                parallel_reads_observed=2,
            )

    def test_exact_context_and_tenant_are_required_for_reads(self) -> None:
        self.initialize()
        changed = self.context.model_copy(update={"subject_revision": 8})
        with self.assertRaises(RunBudgetScopeMismatch):
            self.adapter.reserve_reads(
                changed,
                reservation_key=fingerprint_text("read-plan"),
                read_tool_calls=1,
                parallel_reads_observed=1,
            )
        with self.assertRaises(TenantScopeMismatch):
            self.adapter.reserve_reads(
                limited_context(tenant_id="tenant-b"),
                reservation_key=fingerprint_text("read-plan"),
                read_tool_calls=1,
                parallel_reads_observed=1,
            )

    def test_operator_shaped_ids_are_rejected_before_any_query(self) -> None:
        with self.assertRaises(InvalidLookupKey):
            self.adapter.reserve_call(
                tenant_id="tenant-a",
                run_id={"$ne": ""},  # type: ignore[arg-type]
                attempt_id="attempt-1",
                max_calls=2,
                reserved_at=NOW,
            )
        with self.assertRaises(InvalidLookupKey):
            self.reserve_model({"$ne": ""})
        with self.assertRaises(RunBudgetContractError):
            self.adapter.reserve_reads(
                self.context,
                reservation_key={"$ne": ""},  # type: ignore[arg-type]
                read_tool_calls=1,
                parallel_reads_observed=1,
            )
        self.assertEqual(0, self.collection.find_calls)
        self.assertEqual(0, self.collection.cas_calls)

    def test_corrupt_ledger_fails_closed_without_appending(self) -> None:
        self.initialize()
        self.collection.documents[0]["budget_revision"] = 1

        with self.assertRaises(RunBudgetContractError):
            self.reserve_model("attempt-1")
        self.assertEqual(0, self.collection.cas_calls)
        self.assertEqual([], self.collection.documents[0]["model_call_reservations"])

    def test_driver_failures_are_typed_and_sanitized(self) -> None:
        self.initialize()
        self.collection.find_error = RuntimeError(
            "mongodb://operator:secret@example.invalid/private"
        )

        with self.assertRaises(RunBudgetStorageError) as raised:
            self.reserve_model("attempt-1")

        self.assertNotIn("secret", str(raised.exception))
        self.assertEqual("run budget storage operation failed", str(raised.exception))

    def test_rejects_invalid_usage_shapes_before_storage(self) -> None:
        self.initialize()
        find_calls = self.collection.find_calls
        with self.assertRaises(RunBudgetContractError):
            self.adapter.reserve_reads(
                self.context,
                reservation_key=fingerprint_text("read-plan"),
                read_tool_calls=1,
                parallel_reads_observed=2,
            )
        with self.assertRaises(RunBudgetContractError):
            self.adapter.reserve_call(
                tenant_id="tenant-a",
                run_id="run-1",
                attempt_id="attempt-1",
                max_calls=True,
                reserved_at=NOW,
            )
        with self.assertRaises(RunBudgetContractError):
            self.adapter.initialize_run(
                self.context,
                datetime(2026, 8, 17, 12, 0),
            )
        self.assertEqual(find_calls, self.collection.find_calls)

    def test_limit_contract_remains_immutable_after_initialization(self) -> None:
        constrained = limited_context(
            max_model_calls=1,
            max_read_calls=2,
            max_parallel_reads=2,
        )
        adapter = MongoRunBudget(self.collection, tenant_id="tenant-a")
        adapter.initialize_run(constrained, NOW)
        changed_limits = ExecutionLimits(
            max_model_calls=2,
            max_read_tool_calls=2,
            max_parallel_read_tools=2,
        )
        changed = constrained.model_copy(update={"limits": changed_limits})

        with self.assertRaises(RunBudgetScopeMismatch):
            adapter.initialize_run(changed, NOW)


if __name__ == "__main__":
    unittest.main()
