from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

from intent_platform.storage.migrate_run_budgets import migrate

TENANT = "tenant-a"


class _Collection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []

    def find(self, query: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [item for item in self.documents if _matches(item, query)]

    def find_one(self, query: Mapping[str, Any]) -> dict[str, Any] | None:
        return next((item for item in self.documents if _matches(item, query)), None)

    def insert_one(self, document: Mapping[str, Any]) -> None:
        self.documents.append(dict(document))

    def delete_one(self, query: Mapping[str, Any]) -> None:
        for index, item in enumerate(self.documents):
            if _matches(item, query):
                del self.documents[index]
                return

    def count_documents(self, query: Mapping[str, Any]) -> int:
        return len(self.find(query))


class _Database:
    def __init__(self) -> None:
        self.collections: dict[str, _Collection] = {}

    def __getitem__(self, name: str) -> _Collection:
        return self.collections.setdefault(name, _Collection())


def _matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    for field, expected in query.items():
        if isinstance(expected, Mapping) and "$exists" in expected:
            if (field in document) is not expected["$exists"]:
                return False
            continue
        if document.get(field) != expected:
            return False
    return True


def _ledger(run_id: str, *, turn_id: str = "turn-1") -> dict[str, Any]:
    return {
        "_id": f"oid-{run_id}",
        "budget_schema_version": "1.0",
        "budget_revision": 0,
        "tenant_id": TENANT,
        "run_id": run_id,
        "turn_id": turn_id,
        "model_call_reservations": [{"attempt_id": "attempt-1"}],
    }


def _run_record(run_id: str) -> dict[str, Any]:
    return {
        "_id": {"tenant_id": TENANT, "run_id": run_id},
        "tenant_id": TENANT,
        "run_id": run_id,
        "turn_id": "turn-9",
        "reason_code": "read_only_run_completed",
    }


class MigrateRunBudgetsTests(unittest.TestCase):
    def test_a_stray_ledger_moves_and_keeps_what_it_spent(self) -> None:
        database = _Database()
        database["runs"].documents.append(_ledger("run-1"))

        moved, total = migrate(database)

        self.assertEqual((1, 1), (moved, total))
        self.assertEqual([], database["runs"].documents)
        landed = database["run_budgets"].documents[0]
        # The ledger records calls already spent; run_id is derived from the
        # turn, so losing it would hand an old turn a fresh budget.
        self.assertEqual([{"attempt_id": "attempt-1"}], landed["model_call_reservations"])
        self.assertNotIn("_id", landed)

    def test_a_run_record_is_never_touched(self) -> None:
        database = _Database()
        database["runs"].documents.append(_ledger("run-1"))
        database["runs"].documents.append(_run_record("run-2"))

        migrate(database)

        self.assertEqual(
            ["run-2"],
            [item["run_id"] for item in database["runs"].documents],
        )

    def test_running_it_twice_moves_nothing_the_second_time(self) -> None:
        database = _Database()
        database["runs"].documents.append(_ledger("run-1"))
        migrate(database)

        moved, total = migrate(database)

        self.assertEqual((0, 1), (moved, total))

    def test_a_ledger_already_in_place_is_not_duplicated(self) -> None:
        # An interrupted earlier run can leave a copy in both collections.
        database = _Database()
        database["runs"].documents.append(_ledger("run-1"))
        database["run_budgets"].documents.append(
            {key: value for key, value in _ledger("run-1").items() if key != "_id"}
        )

        moved, total = migrate(database)

        self.assertEqual((0, 1), (moved, total))
        self.assertEqual([], database["runs"].documents)

    def test_an_empty_database_is_left_alone(self) -> None:
        self.assertEqual((0, 0), migrate(_Database()))


if __name__ == "__main__":
    unittest.main()
