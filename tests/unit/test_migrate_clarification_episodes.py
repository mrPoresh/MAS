from __future__ import annotations

import unittest
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from intent_platform.storage.migrate_clarification_episodes import migrate


class _UpdateResult:
    def __init__(self, matched_count: int) -> None:
        self.matched_count = matched_count


class _Collection:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents

    def find(self, query: Mapping[str, object]) -> list[dict[str, Any]]:
        if query:
            raise AssertionError("migration must inspect the complete collection")
        return deepcopy(self.documents)

    def update_one(
        self,
        query: Mapping[str, object],
        update: Mapping[str, Mapping[str, object]],
    ) -> _UpdateResult:
        for document in self.documents:
            if _matches(document, query):
                document.update(update.get("$set", {}))
                for field in update.get("$unset", {}):
                    document.pop(field, None)
                return _UpdateResult(1)
        return _UpdateResult(0)


class _Database:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.collection = _Collection(documents)

    def __getitem__(self, name: str) -> _Collection:
        if name != "conversations":
            raise KeyError(name)
        return self.collection


def _matches(document: Mapping[str, object], query: Mapping[str, object]) -> bool:
    for field, expected in query.items():
        if isinstance(expected, Mapping) and "$exists" in expected:
            if (field in document) is not expected["$exists"]:
                return False
        elif document.get(field) != expected:
            return False
    return True


class ClarificationEpisodeMigrationTests(unittest.TestCase):
    def test_missing_and_zero_legacy_state_migrate_idempotently(self) -> None:
        database = _Database(
            [
                {"_id": 1, "tenant_id": "tenant-a", "conversation_id": "one"},
                {
                    "_id": 2,
                    "tenant_id": "tenant-a",
                    "conversation_id": "two",
                    "clarification_attempts": 0,
                },
            ]
        )

        first = migrate(database)
        second = migrate(database)

        self.assertEqual((2, 0, 0), (
            first.migrated,
            first.already_current,
            first.remediation_required,
        ))
        self.assertEqual((0, 2, 0), (
            second.migrated,
            second.already_current,
            second.remediation_required,
        ))
        for document in database.collection.documents:
            self.assertNotIn("clarification_attempts", document)
            self.assertEqual("1.0", document["clarification_episode"]["schema_version"])
            self.assertEqual("idle", document["clarification_episode"]["status"])

    def test_nonzero_invalid_and_dual_authority_require_remediation(self) -> None:
        current = {
            "schema_version": "1.0",
            "episode_id": None,
            "consecutive_unresolved_turns": 0,
            "last_counted_revision": None,
            "last_question_type": None,
            "started_at": None,
            "status": "idle",
        }
        database = _Database(
            [
                {"_id": 1, "clarification_attempts": 2},
                {"_id": 2, "clarification_attempts": True},
                {
                    "_id": 3,
                    "clarification_attempts": 0,
                    "clarification_episode": current,
                },
                {"_id": 4, "clarification_episode": current},
            ]
        )

        result = migrate(database)

        self.assertEqual(0, result.migrated)
        self.assertEqual(1, result.already_current)
        self.assertEqual(3, result.remediation_required)
        self.assertEqual(2, database.collection.documents[0]["clarification_attempts"])

    def test_a_nonzero_record_is_never_overwritten(self) -> None:
        database = _Database([{"_id": 1, "clarification_attempts": 0}])
        database.collection.documents[0]["clarification_attempts"] = 1

        result = migrate(database)

        self.assertEqual(1, result.remediation_required)


if __name__ == "__main__":
    unittest.main()
