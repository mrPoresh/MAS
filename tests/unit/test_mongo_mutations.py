from __future__ import annotations

import copy
import unittest
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, Self

from intent_platform.application.action_executors import (
    ConversationMutation,
    MutationDeadlineExpired,
    MutationReplayConflict,
    MutationTransientError,
    ReplyReplayConflict,
    SubjectRoleGrant,
)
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
DEADLINE = NOW + timedelta(seconds=20)


class _DuplicateKeyError(RuntimeError):
    code = 11000


class _TransientTransactionError(RuntimeError):
    code = 112


class _Collection:
    """Minimal fake supporting exactly the operators the adapters use."""

    def __init__(self, name: str, unique: tuple[tuple[str, ...], ...] = ()) -> None:
        self.name = name
        self.unique = unique
        self.documents: list[dict[str, Any]] = []
        self.fail_insert = False
        self.insert_error: Exception | None = None
        self.find_error: Exception | None = None
        self.hidden_find_count = 0

    def find_one(
        self,
        query: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> dict[str, Any] | None:
        if self.find_error is not None:
            raise self.find_error
        if self.hidden_find_count:
            self.hidden_find_count -= 1
            return None
        return next((item for item in self.documents if _matches(item, query)), None)

    def insert_one(
        self,
        document: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> object:
        if self.insert_error is not None:
            raise self.insert_error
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
            "action_mutations": _Collection(
                "action_mutations",
                (("_id",), ("tenant_id", "idempotency_key")),
            ),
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


class _SequenceClock:
    def __init__(self, *values: datetime) -> None:
        self.values = list(values)

    def __call__(self) -> datetime:
        if len(self.values) > 1:
            return self.values.pop(0)
        return self.values[0]


def _now() -> datetime:
    return NOW


def _matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    for field, expected in query.items():
        actual = document.get(field)
        if isinstance(expected, Mapping):
            for operator, boundary in expected.items():
                if operator == "$nin":
                    values = actual if isinstance(actual, (list, tuple)) else [actual]
                    if any(item in boundary for item in values):
                        return False
                elif operator == "$gte":
                    if actual is None or actual < boundary:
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


def _grant(
    database: _Database,
    *,
    expected_revision: int = 7,
    idempotency_key: str = "bonus-key-1",
    subject_id: str = SUBJECT,
    command_fingerprint: str = "a" * 64,
    deadline_at: datetime = DEADLINE,
    now: datetime = NOW,
    clock: Callable[[], datetime] = _now,
) -> SubjectRoleGrant:
    return MongoSubjectRoles(
        database,
        tenant_id=TENANT,
        client=_Client(database),
        clock=clock,
    ).grant_role_if_absent(
        tenant_id=TENANT,
        subject_id=subject_id,
        role="bonus_req",
        blocked_by=BLOCKED,
        expected_revision=expected_revision,
        idempotency_key=idempotency_key,
        command_fingerprint=command_fingerprint,
        deadline_at=deadline_at,
        now=now,
    )


class SubjectRoleGrantTests(unittest.TestCase):
    def test_an_eligible_subject_gains_the_role_once(self) -> None:
        database = _database()

        result = _grant(database)

        self.assertTrue(result.granted)
        self.assertEqual(7, result.before_revision)
        self.assertEqual(8, result.after_revision)
        self.assertEqual(NOW, result.committed_at)
        self.assertEqual(
            ["player", "bonus_req"],
            database["users"].documents[0]["roles"],
        )
        provenance = database["action_mutations"].documents[0]
        self.assertEqual("1.0", provenance["schema_version"])
        self.assertEqual("bonus-key-1", provenance["idempotency_key"])
        self.assertEqual("subject_role_grant", provenance["mutation_kind"])
        self.assertEqual((7, 8), (provenance["before_revision"], provenance["after_revision"]))
        self.assertEqual(NOW, provenance["committed_at"])

    def test_exact_role_grant_replay_returns_the_original_applied_outcome(self) -> None:
        database = _database()
        first = _grant(database)
        database["users"].documents[0]["revision"] = 12

        replayed = _grant(
            database,
            now=NOW + timedelta(minutes=5),
            clock=lambda: DEADLINE + timedelta(minutes=1),
        )

        self.assertEqual(first, replayed)
        self.assertEqual(1, len(database["action_mutations"].documents))
        self.assertEqual(1, database["users"].documents[0]["roles"].count("bonus_req"))

    def test_concurrent_exact_role_grant_replay_absorbs_the_winner(self) -> None:
        database = _database()
        winner = _grant(database)
        database["action_mutations"].hidden_find_count = 1

        raced = _grant(
            database,
            now=NOW + timedelta(minutes=5),
            clock=lambda: DEADLINE + timedelta(minutes=1),
        )

        self.assertEqual(winner, raced)
        self.assertEqual(1, len(database["action_mutations"].documents))

    def test_role_grant_key_cannot_drift_payload_fence_or_target(self) -> None:
        for drift in ("payload", "fence", "target"):
            with self.subTest(drift=drift):
                database = _database()
                _grant(database)
                database["users"].documents.append(
                    {
                        "tenant_id": TENANT,
                        "user_id": "user-2",
                        "roles": ["player"],
                        "revision": 7,
                        "is_active": True,
                        "updated_at": NOW,
                    }
                )

                with self.assertRaises(MutationReplayConflict):
                    _grant(
                        database,
                        expected_revision=6 if drift == "fence" else 7,
                        subject_id="user-2" if drift == "target" else SUBJECT,
                        command_fingerprint=(
                            "c" * 64 if drift == "payload" else "a" * 64
                        ),
                    )

                self.assertEqual(["player"], database["users"].documents[1]["roles"])

    def test_role_grant_provenance_insert_failure_rolls_back_the_role(self) -> None:
        database = _database()
        database["action_mutations"].fail_insert = True

        with self.assertRaises(RuntimeError):
            _grant(database)

        self.assertEqual(["player"], database["users"].documents[0]["roles"])
        self.assertEqual(7, database["users"].documents[0]["revision"])
        self.assertEqual([], database["action_mutations"].documents)

    def test_a_transient_role_grant_conflict_is_retryable_and_rolls_back(self) -> None:
        database = _database()
        database["action_mutations"].insert_error = _TransientTransactionError(
            "write conflict"
        )

        with self.assertRaises(MutationTransientError):
            _grant(database)

        self.assertEqual(["player"], database["users"].documents[0]["roles"])
        self.assertEqual(7, database["users"].documents[0]["revision"])
        self.assertEqual([], database["action_mutations"].documents)

    def test_a_transient_initial_provenance_read_is_retryable(self) -> None:
        database = _database()
        database["action_mutations"].find_error = _TransientTransactionError(
            "read conflict"
        )

        with self.assertRaises(MutationTransientError):
            _grant(database)

        self.assertEqual(["player"], database["users"].documents[0]["roles"])
        self.assertEqual([], database["action_mutations"].documents)

    def test_a_new_role_grant_after_its_deadline_writes_nothing(self) -> None:
        database = _database()

        with self.assertRaises(MutationDeadlineExpired):
            _grant(
                database,
                now=NOW,
                clock=lambda: DEADLINE + timedelta(microseconds=1),
            )

        self.assertEqual(["player"], database["users"].documents[0]["roles"])
        self.assertEqual(7, database["users"].documents[0]["revision"])
        self.assertEqual([], database["action_mutations"].documents)

    def test_a_role_grant_wait_crossing_the_deadline_rolls_back(self) -> None:
        database = _database()

        with self.assertRaises(MutationDeadlineExpired):
            _grant(database, clock=_SequenceClock(NOW, DEADLINE + timedelta(microseconds=1)))

        self.assertEqual(["player"], database["users"].documents[0]["roles"])
        self.assertEqual(7, database["users"].documents[0]["revision"])
        self.assertEqual([], database["action_mutations"].documents)

    def test_a_clock_behind_logical_now_cannot_backdate_the_mutation(self) -> None:
        database = _database()
        logical_now = NOW + timedelta(seconds=10)

        result = _grant(database, now=logical_now, clock=lambda: NOW)

        self.assertEqual(logical_now, result.committed_at)
        self.assertEqual(
            logical_now,
            database["action_mutations"].documents[0]["committed_at"],
        )

    def test_a_non_millisecond_clock_is_rounded_forward_before_persistence(self) -> None:
        database = _database()
        observed = NOW + timedelta(microseconds=54)
        persisted = NOW + timedelta(milliseconds=1)

        result = _grant(database, now=NOW, clock=lambda: observed)

        self.assertEqual(persisted, result.committed_at)
        self.assertEqual(
            persisted,
            database["action_mutations"].documents[0]["committed_at"],
        )
        self.assertEqual(persisted, database["users"].documents[0]["updated_at"])

    def test_malformed_role_grant_provenance_fails_closed(self) -> None:
        for corruption in (
            "extra",
            "tenant",
            "key",
            "revisions",
            "time",
            "late_time",
        ):
            with self.subTest(corruption=corruption):
                database = _database()
                _grant(database)
                provenance = database["action_mutations"].documents[0]
                if corruption == "extra":
                    provenance["provider_private"] = True
                elif corruption == "tenant":
                    provenance["tenant_id"] = "tenant-other"
                elif corruption == "key":
                    provenance["idempotency_key"] = "bonus-key-other"
                elif corruption == "revisions":
                    provenance["after_revision"] = 99
                elif corruption == "time":
                    provenance["committed_at"] = NOW.replace(tzinfo=None)
                else:
                    provenance["committed_at"] = DEADLINE + timedelta(microseconds=1)

                with self.assertRaises(MutationReplayConflict):
                    _grant(database, now=NOW + timedelta(minutes=5))

    def test_a_blocked_subject_is_never_written(self) -> None:
        database = _database(roles=("player", "bonus_blocked"))

        result = _grant(database)

        self.assertFalse(result.granted)
        self.assertIsNone(result.committed_at)
        self.assertEqual(("bonus_blocked",), result.blocking_roles)
        self.assertEqual(7, database["users"].documents[0]["revision"])
        self.assertEqual(["player", "bonus_blocked"], database["users"].documents[0]["roles"])
        self.assertEqual([], database["action_mutations"].documents)

    def test_an_existing_request_blocks_a_second_one(self) -> None:
        database = _database(roles=("player", "bonus_req"))

        result = _grant(database)

        self.assertFalse(result.granted)
        self.assertEqual(("bonus_req",), result.blocking_roles)
        self.assertEqual(1, database["users"].documents[0]["roles"].count("bonus_req"))

    def test_two_different_commands_on_the_same_revision_cannot_both_grant(self) -> None:
        database = _database()

        first = _grant(database, idempotency_key="bonus-key-1")
        second = _grant(database, idempotency_key="bonus-key-2")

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
        database = _database()
        roles = MongoSubjectRoles(
            database,
            tenant_id=TENANT,
            client=_Client(database),
            clock=_now,
        )

        with self.assertRaises(RepositoryContractError):
            roles.grant_role_if_absent(
                tenant_id="tenant-b",
                subject_id=SUBJECT,
                role="bonus_req",
                blocked_by=BLOCKED,
                expected_revision=7,
                idempotency_key="bonus-key-1",
                command_fingerprint="a" * 64,
                deadline_at=DEADLINE,
                now=NOW,
            )

    def test_a_naive_clock_is_refused(self) -> None:
        database = _database()
        roles = MongoSubjectRoles(
            database,
            tenant_id=TENANT,
            client=_Client(database),
            clock=_now,
        )

        with self.assertRaises(ValueError):
            roles.grant_role_if_absent(
                tenant_id=TENANT,
                subject_id=SUBJECT,
                role="bonus_req",
                blocked_by=BLOCKED,
                expected_revision=7,
                idempotency_key="bonus-key-1",
                command_fingerprint="a" * 64,
                deadline_at=DEADLINE,
                now=NOW.replace(tzinfo=None),
            )


class OperatorHandoffTests(unittest.TestCase):
    def _require(
        self,
        database: _Database,
        *,
        expected_revision: int = 4,
        idempotency_key: str = "handoff-key-1",
        conversation_id: str = CONVERSATION,
        reason_code: str = "operator_requested",
        command_fingerprint: str = "b" * 64,
        deadline_at: datetime = DEADLINE,
        now: datetime = NOW,
        clock: Callable[[], datetime] = _now,
    ) -> ConversationMutation:
        return MongoOperatorHandoff(
            database,
            tenant_id=TENANT,
            client=_Client(database),
            clock=clock,
        ).require_operator(
            tenant_id=TENANT,
            conversation_id=conversation_id,
            reason_code=reason_code,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            command_fingerprint=command_fingerprint,
            deadline_at=deadline_at,
            now=now,
        )

    def test_a_conversation_is_flagged_once(self) -> None:
        database = _database()

        result = self._require(database)

        self.assertTrue(result.applied)
        self.assertEqual(4, result.before_revision)
        self.assertEqual(5, result.after_revision)
        self.assertEqual(NOW, result.committed_at)
        conversation = database["conversations"].documents[0]
        self.assertTrue(conversation["requires_operator"])
        self.assertEqual(NOW, conversation["operator_required_at"])

    def test_exact_handoff_replay_returns_the_original_applied_outcome(self) -> None:
        database = _database()
        first = self._require(database)
        database["conversations"].documents[0]["revision"] = 9

        replayed = self._require(
            database,
            now=NOW + timedelta(minutes=5),
            clock=lambda: DEADLINE + timedelta(minutes=1),
        )

        self.assertEqual(first, replayed)
        self.assertEqual(1, len(database["action_mutations"].documents))

    def test_handoff_uses_one_bson_safe_authoritative_clock(self) -> None:
        database = _database()
        observed = NOW + timedelta(microseconds=1_234)
        persisted = NOW + timedelta(milliseconds=2)

        result = self._require(database, clock=lambda: observed)

        self.assertEqual(persisted, result.committed_at)
        self.assertEqual(
            persisted,
            database["action_mutations"].documents[0]["committed_at"],
        )
        conversation = database["conversations"].documents[0]
        self.assertEqual(persisted, conversation["updated_at"])
        self.assertEqual(persisted, conversation["operator_required_at"])

    def test_concurrent_exact_handoff_replay_absorbs_the_winner(self) -> None:
        database = _database()
        winner = self._require(database)
        database["action_mutations"].hidden_find_count = 1

        raced = self._require(
            database,
            now=NOW + timedelta(minutes=5),
            clock=lambda: DEADLINE + timedelta(minutes=1),
        )

        self.assertEqual(winner, raced)
        self.assertEqual(1, len(database["action_mutations"].documents))

    def test_handoff_key_cannot_drift_reason_fence_or_target(self) -> None:
        cases = (
            {"reason_code": "different_reason"},
            {"expected_revision": 3},
            {"command_fingerprint": "c" * 64},
        )
        for update in cases:
            with self.subTest(update=update):
                database = _database()
                self._require(database)

                with self.assertRaises(MutationReplayConflict):
                    self._require(database, **update)

        database = _database()
        self._require(database)
        database["conversations"].documents.append(
            {
                "tenant_id": TENANT,
                "conversation_id": "conversation-2",
                "user_id": SUBJECT,
                "revision": 4,
                "requires_operator": False,
                "last_message_sequence": 0,
                "updated_at": NOW,
            }
        )
        with self.assertRaises(MutationReplayConflict):
            self._require(database, conversation_id="conversation-2")
        self.assertFalse(database["conversations"].documents[1]["requires_operator"])

    def test_handoff_provenance_insert_failure_rolls_back_the_flag(self) -> None:
        database = _database()
        database["action_mutations"].fail_insert = True

        with self.assertRaises(RuntimeError):
            self._require(database)

        conversation = database["conversations"].documents[0]
        self.assertFalse(conversation["requires_operator"])
        self.assertEqual(4, conversation["revision"])
        self.assertEqual([], database["action_mutations"].documents)

    def test_a_new_handoff_after_its_deadline_writes_nothing(self) -> None:
        database = _database()

        with self.assertRaises(MutationDeadlineExpired):
            self._require(
                database,
                now=NOW,
                clock=lambda: DEADLINE + timedelta(microseconds=1),
            )

        conversation = database["conversations"].documents[0]
        self.assertFalse(conversation["requires_operator"])
        self.assertEqual(4, conversation["revision"])
        self.assertEqual([], database["action_mutations"].documents)

    def test_an_already_flagged_conversation_is_not_written_again(self) -> None:
        database = _database(requires_operator=True)

        result = self._require(database)

        self.assertFalse(result.applied)
        self.assertIsNone(result.committed_at)
        self.assertEqual(4, database["conversations"].documents[0]["revision"])
        self.assertEqual([], database["action_mutations"].documents)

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
    def _store(
        self,
        database: _Database,
        *,
        clock: Callable[[], datetime] = _now,
    ) -> MongoReplyStore:
        return MongoReplyStore(
            _Client(database),
            database,
            tenant_id=TENANT,
            clock=clock,
        )

    def _reply(
        self,
        database: _Database,
        *,
        expected_revision: int = 4,
        idempotency_key: str = "key-1",
        conversation_id: str = CONVERSATION,
        language: str = "ru",
        text: str = "Готово.",
        command_fingerprint: str = "d" * 64,
        deadline_at: datetime = DEADLINE,
        now: datetime = NOW,
        clock: Callable[[], datetime] = _now,
    ) -> ConversationMutation:
        return self._store(database, clock=clock).store_reply(
            tenant_id=TENANT,
            conversation_id=conversation_id,
            idempotency_key=idempotency_key,
            language=language,
            text=text,
            expected_revision=expected_revision,
            command_fingerprint=command_fingerprint,
            deadline_at=deadline_at,
            now=now,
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
        self.assertEqual(
            {
                "schema_version": "1.0",
                "idempotency_key": "key-1",
                "content_fingerprint": message["delivery_provenance"]["content_fingerprint"],
                "minimum_conversation_revision": 4,
                "before_conversation_revision": 4,
                "after_conversation_revision": 5,
            },
            message["delivery_provenance"],
        )
        self.assertEqual(64, len(message["delivery_provenance"]["content_fingerprint"]))

    def test_reply_receipt_clock_matches_every_bson_backed_write(self) -> None:
        database = _database()
        observed = NOW + timedelta(microseconds=542)
        persisted = NOW + timedelta(milliseconds=1)

        result = self._reply(database, clock=lambda: observed)

        self.assertEqual(persisted, result.committed_at)
        self.assertEqual(
            persisted,
            database["action_mutations"].documents[0]["committed_at"],
        )
        self.assertEqual(persisted, database["messages"].documents[0]["created_at"])
        self.assertEqual(
            persisted,
            database["conversations"].documents[0]["updated_at"],
        )
        replayed = self._reply(
            database,
            now=NOW + timedelta(minutes=5),
            clock=lambda: DEADLINE + timedelta(minutes=1),
        )
        self.assertEqual(result, replayed)

    def test_reply_rounding_past_the_deadline_rolls_back(self) -> None:
        database = _database()
        deadline = DEADLINE + timedelta(microseconds=500)

        with self.assertRaises(MutationDeadlineExpired):
            self._reply(
                database,
                deadline_at=deadline,
                clock=lambda: deadline,
            )

        conversation = database["conversations"].documents[0]
        self.assertEqual(4, conversation["revision"])
        self.assertEqual(3, conversation["last_message_sequence"])
        self.assertEqual([], database["messages"].documents)
        self.assertEqual([], database["action_mutations"].documents)

    def test_exact_replay_returns_the_original_success_without_a_second_write(self) -> None:
        database = _database()
        first = self._reply(database)
        conversation = database["conversations"].documents[0]
        conversation["revision"] = 9
        conversation["last_message_sequence"] = 8

        second = self._reply(
            database,
            now=NOW + timedelta(minutes=5),
            clock=lambda: DEADLINE + timedelta(minutes=1),
        )

        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertEqual(first, second)
        self.assertEqual(1, len(database["messages"].documents))
        self.assertEqual(9, conversation["revision"])
        self.assertEqual(8, conversation["last_message_sequence"])

    def test_a_duplicate_key_race_replays_the_concurrent_winner(self) -> None:
        winner_database = _database()
        winner = self._reply(winner_database)
        winner_message = copy.deepcopy(winner_database["messages"].documents[0])
        winner_mutation = copy.deepcopy(
            winner_database["action_mutations"].documents[0]
        )
        database = _database(conversation_revision=5, last_message_sequence=4)
        messages = database["messages"]
        messages.documents.append(winner_message)
        messages.hidden_find_count = 1
        mutations = database["action_mutations"]
        mutations.documents.append(winner_mutation)
        mutations.hidden_find_count = 1

        raced = self._reply(
            database,
            now=NOW + timedelta(minutes=5),
            clock=lambda: DEADLINE + timedelta(minutes=1),
        )

        self.assertEqual(winner, raced)
        self.assertEqual(1, len(messages.documents))
        self.assertEqual(5, database["conversations"].documents[0]["revision"])
        self.assertEqual(4, database["conversations"].documents[0]["last_message_sequence"])

    def test_a_newer_inbound_revision_does_not_cancel_delivery(self) -> None:
        database = _database(conversation_revision=9, last_message_sequence=8)

        result = self._reply(database, expected_revision=4)

        self.assertTrue(result.applied)
        self.assertEqual(9, result.before_revision)
        self.assertEqual(10, result.after_revision)
        self.assertEqual(9, result.sequence)

    def test_a_new_reply_after_its_deadline_writes_nothing(self) -> None:
        database = _database()

        with self.assertRaises(MutationDeadlineExpired):
            self._reply(
                database,
                now=NOW,
                clock=lambda: DEADLINE + timedelta(microseconds=1),
            )

        conversation = database["conversations"].documents[0]
        self.assertEqual(4, conversation["revision"])
        self.assertEqual(3, conversation["last_message_sequence"])
        self.assertEqual([], database["messages"].documents)

    def test_a_reply_wait_crossing_the_deadline_rolls_back(self) -> None:
        database = _database()

        with self.assertRaises(MutationDeadlineExpired):
            self._reply(
                database,
                clock=_SequenceClock(NOW, DEADLINE + timedelta(microseconds=1)),
            )

        conversation = database["conversations"].documents[0]
        self.assertEqual(4, conversation["revision"])
        self.assertEqual(3, conversation["last_message_sequence"])
        self.assertEqual([], database["messages"].documents)
        self.assertEqual([], database["action_mutations"].documents)

    def test_a_transient_reply_conflict_is_retryable_and_rolls_back(self) -> None:
        database = _database()
        database["action_mutations"].insert_error = _TransientTransactionError(
            "write conflict"
        )

        with self.assertRaises(MutationTransientError):
            self._reply(database)

        conversation = database["conversations"].documents[0]
        self.assertEqual(4, conversation["revision"])
        self.assertEqual(3, conversation["last_message_sequence"])
        self.assertEqual([], database["messages"].documents)
        self.assertEqual([], database["action_mutations"].documents)

    def test_a_transient_exact_replay_read_is_retryable(self) -> None:
        database = _database()
        self._reply(database)
        database["messages"].find_error = _TransientTransactionError("read conflict")

        with self.assertRaises(MutationTransientError):
            self._reply(database, clock=lambda: DEADLINE + timedelta(minutes=1))

        self.assertEqual(1, len(database["messages"].documents))

    def test_a_three_letter_reply_language_round_trips_through_business_codec(self) -> None:
        from intent_platform.storage.business_codec import message_from_document

        database = _database()
        self._reply(database, language="fil")

        stored = message_from_document(database["messages"].documents[0])

        self.assertEqual("fil", stored.language)

    def test_a_stale_revision_writes_neither_message_nor_revision(self) -> None:
        database = _database(conversation_revision=3)

        result = self._reply(database)

        self.assertFalse(result.applied)
        self.assertEqual(3, result.before_revision)
        self.assertEqual(0, len(database["messages"].documents))
        self.assertEqual(3, database["conversations"].documents[0]["revision"])

    def test_a_different_key_stores_a_distinct_reply(self) -> None:
        database = _database()
        first = self._reply(database, idempotency_key="key-1")

        second = self._reply(database, expected_revision=4, idempotency_key="key-2")

        self.assertTrue(second.applied)
        self.assertNotEqual(first.message_id, second.message_id)
        self.assertEqual(2, len(database["messages"].documents))
        self.assertEqual(5, second.sequence)
        self.assertEqual(6, second.after_revision)

    def test_two_delivery_commands_share_a_minimum_without_losing_a_reply(self) -> None:
        database = _database()

        first = self._reply(database, expected_revision=4, idempotency_key="key-1")
        second = self._reply(database, expected_revision=4, idempotency_key="key-2")

        self.assertEqual((4, 5), (first.before_revision, first.after_revision))
        self.assertEqual((5, 6), (second.before_revision, second.after_revision))
        self.assertEqual((4, 5), (first.sequence, second.sequence))
        self.assertEqual(2, len(database["messages"].documents))

    def test_the_same_key_cannot_change_scope_content_language_or_minimum(self) -> None:
        cases = (
            {"text": "Другой текст."},
            {"language": "pl"},
            {"expected_revision": 5},
            {"command_fingerprint": "e" * 64},
            {"deadline_at": DEADLINE + timedelta(seconds=1)},
        )
        for update in cases:
            with self.subTest(update=update):
                database = _database()
                self._reply(database)

                with self.assertRaises(ReplyReplayConflict):
                    self._reply(database, **update)

        database = _database()
        self._reply(database)
        database["conversations"].documents.append(
            {
                "tenant_id": TENANT,
                "conversation_id": "conversation-2",
                "user_id": SUBJECT,
                "revision": 4,
                "requires_operator": False,
                "last_message_sequence": 0,
                "updated_at": NOW,
            }
        )
        with self.assertRaises(ReplyReplayConflict):
            self._reply(database, conversation_id="conversation-2")

    def test_a_cross_tenant_reply_is_refused(self) -> None:
        with self.assertRaises(RepositoryContractError):
            self._store(_database()).store_reply(
                tenant_id="tenant-b",
                conversation_id=CONVERSATION,
                idempotency_key="key-1",
                language="ru",
                text="Готово.",
                expected_revision=4,
                command_fingerprint="d" * 64,
                deadline_at=DEADLINE,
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

    def test_a_pre_existing_message_without_exact_provenance_fails_closed(self) -> None:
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

        with self.assertRaises(ReplyReplayConflict):
            self._reply(database)

        self.assertEqual(4, database["conversations"].documents[0]["revision"])


class ExecutorOverMongoTests(unittest.TestCase):
    """The adapters must satisfy the executor ports, not merely resemble them."""

    def test_request_bonus_runs_end_to_end_against_the_store(self) -> None:
        from intent_platform.application.action_executors import RequestBonusExecutor
        from intent_platform.domain.enums import ReceiptStatus

        from tests.unit.factories import ACTION_BINDING_LOCK
        from tests.unit.test_invariants import chain

        database = _database()
        executor = RequestBonusExecutor(
            roles=MongoSubjectRoles(
                database,
                tenant_id=TENANT,
                client=_Client(database),
                clock=_now,
            ),
            binding=ACTION_BINDING_LOCK,
        )

        command = chain().command
        receipt = executor.execute(command, now=NOW)
        database["users"].documents[0]["revision"] = 12
        replayed = executor.execute(command, now=NOW + timedelta(minutes=5))

        self.assertEqual(ReceiptStatus.COMPLETED, receipt.status)
        self.assertEqual("bonus_request_added", receipt.result_code)
        self.assertEqual(7, receipt.before_subject_revision)
        self.assertEqual(8, receipt.after_subject_revision)
        self.assertEqual(receipt, replayed)
        self.assertIn("bonus_req", database["users"].documents[0]["roles"])

    def test_operator_handoff_replay_recreates_the_completed_receipt(self) -> None:
        from intent_platform.application.action_executors import (
            MarkOperatorRequiredExecutor,
        )
        from intent_platform.domain.enums import ActionName, ReceiptStatus

        from tests.unit.test_action_executors import _binding, _command

        database = _database()
        command = _command(ActionName.MARK_OPERATOR_REQUIRED)
        executor = MarkOperatorRequiredExecutor(
            handoff=MongoOperatorHandoff(
                database,
                tenant_id=TENANT,
                client=_Client(database),
                clock=_now,
            ),
            binding=_binding(ActionName.MARK_OPERATOR_REQUIRED),
        )

        first = executor.execute(command, now=NOW)
        database["conversations"].documents[0]["revision"] = 9
        replayed = executor.execute(command, now=NOW + timedelta(minutes=5))

        self.assertEqual(ReceiptStatus.COMPLETED, first.status)
        self.assertEqual(first, replayed)
        self.assertEqual(1, len(database["action_mutations"].documents))

    def test_a_blocked_account_produces_a_no_effect_receipt(self) -> None:
        from intent_platform.application.action_executors import RequestBonusExecutor
        from intent_platform.domain.enums import ReceiptStatus

        from tests.unit.factories import ACTION_BINDING_LOCK
        from tests.unit.test_invariants import chain

        database = _database(roles=("player", "bonus_blocked"))
        executor = RequestBonusExecutor(
            roles=MongoSubjectRoles(
                database,
                tenant_id=TENANT,
                client=_Client(database),
                clock=_now,
            ),
            binding=ACTION_BINDING_LOCK,
        )

        receipt = executor.execute(chain().command, now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("bonus_blocked_role_present", receipt.result_code)
        self.assertEqual(
            receipt.before_subject_revision,
            receipt.after_subject_revision,
        )
        self.assertEqual(7, database["users"].documents[0]["revision"])

    def test_store_reply_replay_recreates_the_completed_receipt_after_new_inbound(self) -> None:
        from intent_platform.application.action_executors import StoreReplyExecutor
        from intent_platform.domain.enums import ActionName, ReceiptStatus

        from tests.unit.test_action_executors import _binding, _command

        database = _database()
        command = _command(ActionName.STORE_REPLY)
        executor = StoreReplyExecutor(
            replies=MongoReplyStore(
                _Client(database),
                database,
                tenant_id=TENANT,
                clock=_now,
            ),
            binding=_binding(ActionName.STORE_REPLY),
        )

        first = executor.execute(command, now=NOW)
        conversation = database["conversations"].documents[0]
        conversation["revision"] = 9
        conversation["last_message_sequence"] = 8
        replayed = executor.execute(command, now=NOW + timedelta(minutes=5))

        self.assertEqual(ReceiptStatus.COMPLETED, first.status)
        self.assertEqual(first, replayed)
        self.assertEqual(1, len(database["messages"].documents))
        self.assertEqual(9, conversation["revision"])


class ClockTests(unittest.TestCase):
    def test_a_future_clock_is_still_accepted_but_must_be_aware(self) -> None:
        database = _database()

        result = MongoOperatorHandoff(
            database,
            tenant_id=TENANT,
            client=_Client(database),
            clock=lambda: NOW + timedelta(hours=1),
        ).require_operator(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            reason_code="operator_requested",
            expected_revision=4,
            idempotency_key="handoff-key-1",
            command_fingerprint="b" * 64,
            deadline_at=NOW + timedelta(hours=2),
            now=NOW + timedelta(hours=1),
        )

        self.assertTrue(result.applied)


if __name__ == "__main__":
    unittest.main()
