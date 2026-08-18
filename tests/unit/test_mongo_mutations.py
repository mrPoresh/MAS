from __future__ import annotations

import copy
import unittest
from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, Self

from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.mongo_mutations import (
    MongoMutationError,
    MongoOperatorHandoff,
    MongoReplyStore,
    MongoSubjectRoles,
)

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)
TENANT = "tenant-a"
SUBJECT = "user-1"
CONVERSATION = "conversation-1"
BLOCKED = ("bonus_blocked", "bonus_req")


class _DuplicateKeyError(RuntimeError):
    code = 11000


class _Collection:
    """Minimal fake supporting exactly the operators the adapters use."""

    def __init__(self, name: str, unique: tuple[tuple[str, ...], ...] = ()) -> None:
        self.name = name
        self.unique = unique
        self.documents: list[dict[str, Any]] = []
        self.fail_insert = False

    def find_one(
        self,
        query: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> dict[str, Any] | None:
        return next((item for item in self.documents if _matches(item, query)), None)

    def insert_one(
        self,
        document: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> object:
        if self.fail_insert:
            raise RuntimeError(f"injected {self.name} insert failure")
        candidate = copy.deepcopy(dict(document))
        for fields in self.unique:
            key = tuple(candidate.get(field) for field in fields)
            if any(tuple(item.get(field) for field in fields) == key for item in self.documents):
                raise _DuplicateKeyError(f"duplicate {self.name} {fields}")
        self.documents.append(candidate)
        return object()

    def find_one_and_update(
        self,
        query: Mapping[str, Any],
        update: Mapping[str, Any],
        *,
        return_document: bool = False,
        session: object | None = None,
    ) -> dict[str, Any] | None:
        document = self.find_one(query)
        if document is None:
            return None
        _apply(document, update)
        return copy.deepcopy(document) if return_document else document


class _Database:
    def __init__(self) -> None:
        self.collections: dict[str, _Collection] = {
            "users": _Collection("users", (("tenant_id", "user_id"),)),
            "conversations": _Collection("conversations", (("tenant_id", "conversation_id"),)),
            "messages": _Collection("messages", (("tenant_id", "message_id"),)),
        }

    def __getitem__(self, name: str) -> _Collection:
        return self.collections[name]

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        return {
            name: copy.deepcopy(collection.documents)
            for name, collection in self.collections.items()
        }

    def restore(self, snapshot: Mapping[str, list[dict[str, Any]]]) -> None:
        for name, documents in snapshot.items():
            self.collections[name].documents = copy.deepcopy(documents)


class _Transaction(AbstractContextManager[object]):
    def __init__(self, database: _Database) -> None:
        self.database = database
        self.before: dict[str, list[dict[str, Any]]] | None = None

    def __enter__(self) -> object:
        self.before = self.database.snapshot()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if exc_type is not None and self.before is not None:
            self.database.restore(self.before)


class _Session(AbstractContextManager["_Session"]):
    def __init__(self, database: _Database) -> None:
        self.database = database

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        return None

    def start_transaction(self) -> _Transaction:
        return _Transaction(self.database)


class _Client:
    def __init__(self, database: _Database) -> None:
        self.database = database

    def start_session(self) -> _Session:
        return _Session(self.database)


def _matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    for field, expected in query.items():
        actual = document.get(field)
        if isinstance(expected, Mapping):
            for operator, boundary in expected.items():
                if operator == "$nin":
                    values = actual if isinstance(actual, (list, tuple)) else [actual]
                    if any(item in boundary for item in values):
                        return False
                else:
                    raise AssertionError(f"unsupported fake query operator {operator}")
        elif actual != expected:
            return False
    return True


def _apply(document: dict[str, Any], update: Mapping[str, Any]) -> None:
    for operator, values in update.items():
        for field, value in values.items():
            if operator == "$set":
                document[field] = value
            elif operator == "$inc":
                document[field] = int(document.get(field, 0)) + int(value)
            elif operator == "$addToSet":
                current = list(document.get(field) or [])
                if value not in current:
                    current.append(value)
                document[field] = current
            else:
                raise AssertionError(f"unsupported fake update operator {operator}")


def _database(
    *,
    roles: tuple[str, ...] = ("player",),
    revision: int = 7,
    is_active: bool = True,
    conversation_revision: int = 4,
    requires_operator: bool = False,
    last_message_sequence: int = 3,
) -> _Database:
    database = _Database()
    database["users"].documents.append(
        {
            "tenant_id": TENANT,
            "user_id": SUBJECT,
            "roles": list(roles),
            "revision": revision,
            "is_active": is_active,
            "updated_at": NOW,
        }
    )
    database["conversations"].documents.append(
        {
            "tenant_id": TENANT,
            "conversation_id": CONVERSATION,
            "user_id": SUBJECT,
            "revision": conversation_revision,
            "requires_operator": requires_operator,
            "last_message_sequence": last_message_sequence,
            "updated_at": NOW,
        }
    )
    return database


def _grant(database: _Database, *, expected_revision: int = 7):
    return MongoSubjectRoles(database, tenant_id=TENANT).grant_role_if_absent(  # type: ignore[arg-type]
        tenant_id=TENANT,
        subject_id=SUBJECT,
        role="bonus_req",
        blocked_by=BLOCKED,
        expected_revision=expected_revision,
        now=NOW,
    )


class SubjectRoleGrantTests(unittest.TestCase):
    def test_an_eligible_subject_gains_the_role_once(self) -> None:
        database = _database()

        result = _grant(database)

        self.assertTrue(result.granted)
        self.assertEqual(7, result.before_revision)
        self.assertEqual(8, result.after_revision)
        self.assertEqual(
            ["player", "bonus_req"],
            database["users"].documents[0]["roles"],
        )

    def test_a_blocked_subject_is_never_written(self) -> None:
        database = _database(roles=("player", "bonus_blocked"))

        result = _grant(database)

        self.assertFalse(result.granted)
        self.assertEqual(("bonus_blocked",), result.blocking_roles)
        self.assertEqual(7, database["users"].documents[0]["revision"])
        self.assertEqual(["player", "bonus_blocked"], database["users"].documents[0]["roles"])

    def test_an_existing_request_blocks_a_second_one(self) -> None:
        database = _database(roles=("player", "bonus_req"))

        result = _grant(database)

        self.assertFalse(result.granted)
        self.assertEqual(("bonus_req",), result.blocking_roles)
        self.assertEqual(1, database["users"].documents[0]["roles"].count("bonus_req"))

    def test_two_runs_on_the_same_revision_cannot_both_grant(self) -> None:
        database = _database()

        first = _grant(database)
        second = _grant(database)

        self.assertTrue(first.granted)
        self.assertFalse(second.granted)
        self.assertEqual(8, database["users"].documents[0]["revision"])
        self.assertEqual(1, database["users"].documents[0]["roles"].count("bonus_req"))

    def test_a_stale_revision_is_never_written(self) -> None:
        database = _database(revision=9)

        result = _grant(database)

        self.assertFalse(result.granted)
        self.assertEqual(9, result.before_revision)
        self.assertEqual((), result.blocking_roles)
        self.assertEqual(["player"], database["users"].documents[0]["roles"])

    def test_an_inactive_subject_is_never_written(self) -> None:
        database = _database(is_active=False)

        result = _grant(database)

        self.assertFalse(result.granted)
        self.assertEqual(["player"], database["users"].documents[0]["roles"])

    def test_a_missing_subject_fails_closed(self) -> None:
        database = _Database()

        with self.assertRaises(MongoMutationError):
            _grant(database)

    def test_a_cross_tenant_grant_is_refused(self) -> None:
        roles = MongoSubjectRoles(_database(), tenant_id=TENANT)  # type: ignore[arg-type]

        with self.assertRaises(RepositoryContractError):
            roles.grant_role_if_absent(
                tenant_id="tenant-b",
                subject_id=SUBJECT,
                role="bonus_req",
                blocked_by=BLOCKED,
                expected_revision=7,
                now=NOW,
            )

    def test_a_naive_clock_is_refused(self) -> None:
        roles = MongoSubjectRoles(_database(), tenant_id=TENANT)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            roles.grant_role_if_absent(
                tenant_id=TENANT,
                subject_id=SUBJECT,
                role="bonus_req",
                blocked_by=BLOCKED,
                expected_revision=7,
                now=NOW.replace(tzinfo=None),
            )


class OperatorHandoffTests(unittest.TestCase):
    def _require(self, database: _Database, *, expected_revision: int = 4):
        return MongoOperatorHandoff(database, tenant_id=TENANT).require_operator(  # type: ignore[arg-type]
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            reason_code="operator_requested",
            expected_revision=expected_revision,
            now=NOW,
        )

    def test_a_conversation_is_flagged_once(self) -> None:
        database = _database()

        result = self._require(database)

        self.assertTrue(result.applied)
        self.assertEqual(4, result.before_revision)
        self.assertEqual(5, result.after_revision)
        conversation = database["conversations"].documents[0]
        self.assertTrue(conversation["requires_operator"])
        self.assertEqual(NOW, conversation["operator_required_at"])

    def test_an_already_flagged_conversation_is_not_written_again(self) -> None:
        database = _database(requires_operator=True)

        result = self._require(database)

        self.assertFalse(result.applied)
        self.assertEqual(4, database["conversations"].documents[0]["revision"])

    def test_a_stale_conversation_revision_is_never_written(self) -> None:
        database = _database(conversation_revision=6)

        result = self._require(database)

        self.assertFalse(result.applied)
        self.assertEqual(6, result.before_revision)
        self.assertFalse(database["conversations"].documents[0]["requires_operator"])

    def test_a_missing_conversation_fails_closed(self) -> None:
        with self.assertRaises(MongoMutationError):
            self._require(_Database())


class ReplyStoreTests(unittest.TestCase):
    def _store(self, database: _Database) -> MongoReplyStore:
        return MongoReplyStore(
            _Client(database),  # type: ignore[arg-type]
            database,  # type: ignore[arg-type]
            tenant_id=TENANT,
        )

    def _reply(
        self,
        database: _Database,
        *,
        expected_revision: int = 4,
        idempotency_key: str = "key-1",
    ):
        return self._store(database).store_reply(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            idempotency_key=idempotency_key,
            language="ru",
            text="Готово.",
            expected_revision=expected_revision,
            now=NOW,
        )

    def test_a_reply_is_appended_and_advances_the_conversation(self) -> None:
        database = _database()

        result = self._reply(database)

        self.assertTrue(result.applied)
        self.assertEqual(5, result.after_revision)
        self.assertEqual(4, result.sequence)
        message = database["messages"].documents[0]
        self.assertEqual("outbound", message["direction"])
        self.assertEqual("Готово.", message["text"])
        self.assertEqual(4, message["sequence"])
        self.assertEqual(SUBJECT, message["user_id"])

    def test_a_replayed_reply_is_not_stored_twice(self) -> None:
        database = _database()
        first = self._reply(database)

        second = self._reply(database, expected_revision=5)

        self.assertTrue(first.applied)
        self.assertFalse(second.applied)
        self.assertEqual(first.message_id, second.message_id)
        self.assertEqual(1, len(database["messages"].documents))
        self.assertEqual(5, database["conversations"].documents[0]["revision"])

    def test_a_stale_revision_writes_neither_message_nor_revision(self) -> None:
        database = _database(conversation_revision=9)

        result = self._reply(database)

        self.assertFalse(result.applied)
        self.assertEqual(9, result.before_revision)
        self.assertEqual(0, len(database["messages"].documents))
        self.assertEqual(9, database["conversations"].documents[0]["revision"])

    def test_a_different_key_stores_a_distinct_reply(self) -> None:
        database = _database()
        first = self._reply(database, idempotency_key="key-1")

        second = self._reply(database, expected_revision=5, idempotency_key="key-2")

        self.assertTrue(second.applied)
        self.assertNotEqual(first.message_id, second.message_id)
        self.assertEqual(2, len(database["messages"].documents))
        self.assertEqual(5, second.sequence)

    def test_a_cross_tenant_reply_is_refused(self) -> None:
        with self.assertRaises(RepositoryContractError):
            self._store(_database()).store_reply(
                tenant_id="tenant-b",
                conversation_id=CONVERSATION,
                idempotency_key="key-1",
                language="ru",
                text="Готово.",
                expected_revision=4,
                now=NOW,
            )

    def test_a_failed_message_insert_rolls_back_the_conversation(self) -> None:
        database = _database()
        database["messages"].fail_insert = True

        with self.assertRaises(RuntimeError):
            self._reply(database)

        # The conversation must not keep the revision and sequence it claimed
        # for a reply that never landed.
        conversation = database["conversations"].documents[0]
        self.assertEqual(4, conversation["revision"])
        self.assertEqual(3, conversation["last_message_sequence"])
        self.assertEqual(0, len(database["messages"].documents))

    def test_a_pre_existing_derived_message_short_circuits_before_any_write(self) -> None:
        database = _database()
        probe = _Database()
        probe.restore(database.snapshot())
        derived = self._reply(probe)
        database["messages"].documents.append(
            {
                "tenant_id": TENANT,
                "message_id": derived.message_id,
                "conversation_id": CONVERSATION,
                "sequence": 99,
            }
        )

        result = self._reply(database)

        self.assertFalse(result.applied)
        self.assertEqual(derived.message_id, result.message_id)
        self.assertEqual(4, database["conversations"].documents[0]["revision"])


class ExecutorOverMongoTests(unittest.TestCase):
    """The adapters must satisfy the executor ports, not merely resemble them."""

    def test_request_bonus_runs_end_to_end_against_the_store(self) -> None:
        from intent_platform.application.action_executors import RequestBonusExecutor
        from intent_platform.domain.enums import ReceiptStatus

        from tests.unit.factories import EXECUTOR
        from tests.unit.test_invariants import chain

        database = _database()
        executor = RequestBonusExecutor(
            roles=MongoSubjectRoles(database, tenant_id=TENANT),  # type: ignore[arg-type]
            executor_ref=EXECUTOR,
        )

        receipt = executor.execute(chain().command, now=NOW)

        self.assertEqual(ReceiptStatus.COMPLETED, receipt.status)
        self.assertEqual("bonus_request_added", receipt.result_code)
        self.assertEqual(7, receipt.before_subject_revision)
        self.assertEqual(8, receipt.after_subject_revision)
        self.assertIn("bonus_req", database["users"].documents[0]["roles"])

    def test_a_blocked_account_produces_a_no_effect_receipt(self) -> None:
        from intent_platform.application.action_executors import RequestBonusExecutor
        from intent_platform.domain.enums import ReceiptStatus

        from tests.unit.factories import EXECUTOR
        from tests.unit.test_invariants import chain

        database = _database(roles=("player", "bonus_blocked"))
        executor = RequestBonusExecutor(
            roles=MongoSubjectRoles(database, tenant_id=TENANT),  # type: ignore[arg-type]
            executor_ref=EXECUTOR,
        )

        receipt = executor.execute(chain().command, now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("bonus_blocked_role_present", receipt.result_code)
        self.assertEqual(
            receipt.before_subject_revision,
            receipt.after_subject_revision,
        )
        self.assertEqual(7, database["users"].documents[0]["revision"])


class ClockTests(unittest.TestCase):
    def test_a_future_clock_is_still_accepted_but_must_be_aware(self) -> None:
        database = _database()

        result = MongoOperatorHandoff(database, tenant_id=TENANT).require_operator(  # type: ignore[arg-type]
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            reason_code="operator_requested",
            expected_revision=4,
            now=NOW + timedelta(hours=1),
        )

        self.assertTrue(result.applied)


if __name__ == "__main__":
    unittest.main()
