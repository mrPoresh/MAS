from __future__ import annotations

import copy
import unittest
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Self

from bson import BSON
from bson.codec_options import CodecOptions
from intent_platform.application.turn_worker import (
    TurnAssemblyRetryableError,
    TurnAssemblyTickDisposition,
    TurnAssemblyWorker,
)
from intent_platform.domain.assembly import evaluate_candidate, snapshot_candidate
from intent_platform.observability import TraceContext, new_trace
from intent_platform.storage.errors import IdentityRepositoryError, InvalidLookupKey
from intent_platform.storage.ingress_codec import (
    assembly_event_from_document,
    binding_from_document,
    candidate_record_from_document,
    ingress_document_payload,
    receipt_from_document,
)
from intent_platform.storage.ingress_models import (
    AssemblyLeaseConflict,
    ConversationBindingConflict,
    InboundPersistRequest,
    IngressConcurrencyError,
    IngressIdempotencyConflict,
    MalformedIngressStorage,
    TrustedIdentityPin,
)
from intent_platform.storage.mongo_ingress import MongoIngressRepository

BASE = datetime(2026, 8, 17, 10, 0, tzinfo=UTC)


class DuplicateKeyError(RuntimeError):
    code = 11000


class TransientTransactionFailure(RuntimeError):
    code = 112

    def has_error_label(self, label: str) -> bool:
        return label == "TransientTransactionError"


@dataclass(frozen=True)
class _UpdateResult:
    matched_count: int
    modified_count: int


_UNIQUE_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "conversations": (("tenant_id", "conversation_id"),),
    "messages": (
        ("tenant_id", "message_id"),
        ("tenant_id", "conversation_id", "sequence"),
    ),
    "conversation_bindings": (
        ("tenant_id", "source", "conversation_key"),
        ("tenant_id", "conversation_id"),
    ),
    "ingress_receipts": (
        ("tenant_id", "receipt_id"),
        ("tenant_id", "source", "source_event_id"),
        ("tenant_id", "idempotency_key"),
        ("tenant_id", "message_id"),
        ("tenant_id", "assembly_event_id"),
    ),
    "assembly_events": (
        ("tenant_id", "event_id"),
        ("tenant_id", "trigger_message_id"),
    ),
    "turn_candidates": (("tenant_id", "turn_id"),),
    "turn_snapshots": (
        ("tenant_id", "turn_id"),
        ("tenant_id", "conversation_id", "high_watermark"),
    ),
}


class _FakeCollection:
    def __init__(self, name: str) -> None:
        self.name = name
        self.documents: list[dict[str, object]] = []
        self.force_update_misses = 0
        self.transient_update_failures = 0
        self.fail_insert = False
        self.update_calls = 0

    def find_one(
        self,
        query: Mapping[str, object],
        *,
        session: object | None = None,
    ) -> dict[str, object] | None:
        del session
        return next((item for item in self.documents if _matches(item, query)), None)

    def find(
        self,
        query: Mapping[str, object],
        *,
        sort: list[tuple[str, int]],
        session: object | None = None,
    ) -> list[dict[str, object]]:
        del session
        matches = [item for item in self.documents if _matches(item, query)]
        return _sort_documents(matches, sort)

    def insert_one(
        self,
        document: Mapping[str, object],
        *,
        session: object | None = None,
    ) -> object:
        del session
        if self.fail_insert:
            raise RuntimeError(f"injected {self.name} insert failure")
        candidate = copy.deepcopy(dict(document))
        self._enforce_unique(candidate)
        self.documents.append(candidate)
        return object()

    def update_one(
        self,
        query: Mapping[str, object],
        update: Mapping[str, object],
        *,
        session: object | None = None,
    ) -> _UpdateResult:
        del session
        self.update_calls += 1
        if self.transient_update_failures:
            self.transient_update_failures -= 1
            raise TransientTransactionFailure("injected write conflict")
        if self.force_update_misses:
            self.force_update_misses -= 1
            return _UpdateResult(0, 0)
        document = self.find_one(query)
        if document is None:
            return _UpdateResult(0, 0)
        _apply_update(document, update)
        self._enforce_unique(document, exclude=document)
        return _UpdateResult(1, 1)

    def find_one_and_update(
        self,
        query: Mapping[str, object],
        update: Mapping[str, object],
        *,
        sort: list[tuple[str, int]] | None = None,
        return_document: bool,
        session: object | None = None,
    ) -> dict[str, object] | None:
        del return_document, session
        matches = [item for item in self.documents if _matches(item, query)]
        if sort:
            matches = _sort_documents(matches, sort)
        if not matches:
            return None
        document = matches[0]
        _apply_update(document, update)
        self._enforce_unique(document, exclude=document)
        return document

    def _enforce_unique(
        self,
        candidate: Mapping[str, object],
        *,
        exclude: Mapping[str, object] | None = None,
    ) -> None:
        for fields in _UNIQUE_KEYS.get(self.name, ()):
            key = tuple(_field(candidate, field) for field in fields)
            if any(
                item is not exclude and tuple(_field(item, field) for field in fields) == key
                for item in self.documents
            ):
                raise DuplicateKeyError(f"duplicate {self.name} {fields}")
        if self.name == "turn_candidates" and _field(candidate, "candidate.status") == "open":
            tenant_conversation = (
                _field(candidate, "tenant_id"),
                _field(candidate, "conversation_id"),
            )
            if any(
                item is not exclude
                and _field(item, "candidate.status") == "open"
                and (_field(item, "tenant_id"), _field(item, "conversation_id"))
                == tenant_conversation
                for item in self.documents
            ):
                raise DuplicateKeyError("duplicate open candidate")


class _FakeDatabase:
    def __init__(self) -> None:
        self.collections: dict[str, _FakeCollection] = {}

    def __getitem__(self, name: str) -> _FakeCollection:
        return self.collections.setdefault(name, _FakeCollection(name))

    def snapshot(self) -> dict[str, list[dict[str, object]]]:
        return {
            name: copy.deepcopy(collection.documents)
            for name, collection in self.collections.items()
        }

    def restore(self, snapshot: Mapping[str, list[dict[str, object]]]) -> None:
        for name in set(self.collections) | set(snapshot):
            self[name].documents = copy.deepcopy(snapshot.get(name, []))


class _FakeTransaction(AbstractContextManager[object]):
    def __init__(self, database: _FakeDatabase) -> None:
        self.database = database
        self.before: dict[str, list[dict[str, object]]] | None = None

    def __enter__(self) -> object:
        self.before = self.database.snapshot()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> bool | None:
        del exc_value, traceback
        if exc_type is not None and self.before is not None:
            self.database.restore(self.before)
        return None


class _FakeSession(AbstractContextManager["_FakeSession"]):
    def __init__(self, database: _FakeDatabase) -> None:
        self.database = database

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> bool | None:
        del exc_type, exc_value, traceback
        return None

    def start_transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self.database)


class _FakeClient:
    def __init__(self, database: _FakeDatabase) -> None:
        self.database = database
        self.closed = False

    def __getitem__(self, name: str) -> _FakeDatabase:
        del name
        return self.database

    def start_session(self) -> _FakeSession:
        return _FakeSession(self.database)

    def close(self) -> None:
        self.closed = True


class _Clock:
    def __init__(self, value: datetime = BASE) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def _field(document: Mapping[str, object], path: str) -> object:
    value: object = document
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def _matches(document: Mapping[str, object], query: Mapping[str, object]) -> bool:
    for field, expected in query.items():
        if field == "$or":
            if not isinstance(expected, list) or not any(
                isinstance(item, Mapping) and _matches(document, item) for item in expected
            ):
                return False
            continue
        if field == "$and":
            if not isinstance(expected, list) or not all(
                isinstance(item, Mapping) and _matches(document, item) for item in expected
            ):
                return False
            continue
        actual = _field(document, field)
        if isinstance(expected, Mapping) and any(
            isinstance(key, str) and key.startswith("$") for key in expected
        ):
            for operator, boundary in expected.items():
                if operator == "$gt" and not (actual is not None and actual > boundary):
                    return False
                if operator == "$gte" and not (actual is not None and actual >= boundary):
                    return False
                if operator == "$lt" and not (actual is not None and actual < boundary):
                    return False
                if operator == "$lte" and not (actual is not None and actual <= boundary):
                    return False
                if operator == "$ne" and actual == boundary:
                    return False
        elif actual != expected:
            return False
    return True


def _set_field(document: dict[str, object], path: str, value: object) -> None:
    parts = path.split(".")
    target = document
    for part in parts[:-1]:
        child = target.get(part)
        if not isinstance(child, dict):
            child = {}
            target[part] = child
        target = child
    target[parts[-1]] = copy.deepcopy(value)


def _unset_field(document: dict[str, object], path: str) -> None:
    parts = path.split(".")
    target: object = document
    for part in parts[:-1]:
        if not isinstance(target, dict):
            return
        target = target.get(part)
    if isinstance(target, dict):
        target.pop(parts[-1], None)


def _apply_update(document: dict[str, object], update: Mapping[str, object]) -> None:
    for operator, values in update.items():
        if not isinstance(values, Mapping):
            raise AssertionError("fake update values must be mappings")
        for field, value in values.items():
            if operator == "$set":
                _set_field(document, str(field), value)
            elif operator == "$unset":
                _unset_field(document, str(field))
            elif operator == "$inc":
                current = _field(document, str(field))
                if not isinstance(current, int) or not isinstance(value, int):
                    raise AssertionError("fake $inc requires integers")
                _set_field(document, str(field), current + value)
            else:
                raise AssertionError(f"unsupported fake update operator {operator}")


def _sort_documents(
    documents: list[dict[str, object]],
    sort: list[tuple[str, int]],
) -> list[dict[str, object]]:
    result = list(documents)
    for field, direction in reversed(sort):
        result.sort(key=lambda item: _field(item, field), reverse=direction < 0)
    return result


def request(
    event: int = 1,
    *,
    text: str = "Where is my payout?",
    received_at: datetime | None = None,
    idempotency_key: str | None = None,
    conversation_key: str = "chat-shared",
    identity: TrustedIdentityPin | None = None,
    trace_context: TraceContext | None = None,
) -> InboundPersistRequest:
    return InboundPersistRequest(
        source="test_chat",
        source_event_id=f"event-{event}",
        conversation_key=conversation_key,
        identity=identity
        or TrustedIdentityPin.from_trusted_email(
            user_id="user-shared",
            email="Shared@Example.TEST",
        ),
        source_language="en",
        message_text=text,
        received_at=received_at or BASE + timedelta(seconds=event - 1),
        idempotency_key=idempotency_key or f"idempotency-{event}",
        trace_context=trace_context,
    )


class MongoIngressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = _FakeDatabase()
        self.client = _FakeClient(self.database)
        self.clock = _Clock()
        self.repository = MongoIngressRepository(
            self.database,
            client=self.client,
            tenant_id="tenant-a",
            clock=self.clock,
        )

    def test_concurrency_and_lease_failures_satisfy_worker_retry_port(self) -> None:
        self.assertTrue(issubclass(IngressConcurrencyError, TurnAssemblyRetryableError))
        self.assertTrue(issubclass(AssemblyLeaseConflict, TurnAssemblyRetryableError))

    def test_receipt_provider_failure_is_translated_by_the_adapter(self) -> None:
        class FailingCollection:
            def find_one(self, query: Mapping[str, object]) -> None:
                del query
                raise ConnectionError("provider details")

        class FailingDatabase:
            def __getitem__(self, name: str) -> FailingCollection:
                del name
                return FailingCollection()

        repository = MongoIngressRepository(
            FailingDatabase(),  # type: ignore[arg-type]
            client=self.client,
            tenant_id="tenant-a",
            clock=self.clock,
        )

        with self.assertRaises(IdentityRepositoryError):
            repository.get_receipt(source="local-api", source_event_id="event-1")

    def test_persist_first_transaction_writes_one_canonical_shape(self) -> None:
        result = self.repository.persist(request())

        self.assertFalse(result.replayed)
        self.assertEqual(1, result.conversation_revision)
        self.assertEqual(1, result.message_sequence)
        self.assertTrue(result.receipt_id.startswith("receipt-"))
        for collection in (
            "conversation_bindings",
            "conversations",
            "messages",
            "assembly_events",
            "ingress_receipts",
        ):
            self.assertEqual(1, len(self.database[collection].documents), collection)
        receipt = self.database["ingress_receipts"].documents[0]
        self.assertNotIn("shared@example.test", repr(receipt).lower())
        self.assertNotIn("trusted_lookup_email", receipt)
        self.assertIn("email_fingerprint", repr(receipt))
        self.assertEqual("pending", self.database["assembly_events"].documents[0]["status"])
        self.assertEqual(0, self.database["messages"].update_calls)

    def test_trace_sidecar_survives_durable_event_and_candidate_handoffs(self) -> None:
        trace = new_trace(trace_id="e" * 32)
        self.repository.persist(request(trace_context=trace))

        receipt = self.repository.get_receipt(
            source="test_chat",
            source_event_id="event-1",
        )
        self.assertEqual(trace, receipt.trace_context if receipt is not None else None)
        event = self.repository.claim_due_event(
            worker_id="worker-1",
            now=BASE,
            lease_until=BASE + timedelta(seconds=30),
        )
        assert event is not None
        self.assertEqual(trace, event.trace_context)
        candidate = self.repository.apply_leased_event(
            event_id=event.event_id,
            worker_id="worker-1",
            observed_at=BASE,
        )
        self.assertEqual(trace, candidate.trace_context)

        changed_trace = trace.child(span_id="f" * 16)
        self.assertEqual(
            request(trace_context=trace).idempotency_fingerprint(),
            request(trace_context=changed_trace).idempotency_fingerprint(),
        )
        self.assertNotIn(
            "trace_context",
            request(trace_context=trace).model_dump(mode="python"),
        )

    def test_malformed_trace_sidecars_do_not_quarantine_ingress_records(self) -> None:
        self.repository.persist(request(trace_context=new_trace(trace_id="c" * 32)))

        receipt_document = self.database["ingress_receipts"].documents[0]
        receipt_document["trace_context"] = {"trace_id": "private-malformed-value"}
        receipt = self.repository.get_receipt(
            source="test_chat",
            source_event_id="event-1",
        )
        assert receipt is not None
        self.assertEqual("tenant-a", receipt.tenant_id)
        self.assertIsNone(receipt.trace_context)

        event_document = self.database["assembly_events"].documents[0]
        event_document["trace_context"] = {"trace_id": "private-malformed-value"}
        event = self.repository.claim_due_event(
            worker_id="worker-1",
            now=BASE,
            lease_until=BASE + timedelta(seconds=30),
        )
        assert event is not None
        self.assertEqual("tenant-a", event.tenant_id)
        self.assertIsNone(event.trace_context)
        candidate = self.repository.apply_leased_event(
            event_id=event.event_id,
            worker_id="worker-1",
            observed_at=BASE,
        )
        self.assertIsNone(candidate.trace_context)

        candidate_document = self.database["turn_candidates"].documents[0]
        candidate_document["trace_context"] = {"trace_id": "private-malformed-value"}
        restored = candidate_record_from_document(candidate_document)
        self.assertEqual("tenant-a", restored.tenant_id)
        self.assertIsNone(restored.trace_context)

    def test_exact_replay_does_not_bump_or_schedule_again(self) -> None:
        first = self.repository.persist(request())
        replay = self.repository.persist(request())

        self.assertTrue(replay.replayed)
        self.assertEqual(first.model_copy(update={"replayed": True}), replay)
        self.assertEqual(1, len(self.database["messages"].documents))
        self.assertEqual(1, len(self.database["assembly_events"].documents))
        self.assertEqual(1, self.database["conversations"].documents[0]["revision"])

    def test_retry_receive_time_is_not_part_of_semantic_idempotency(self) -> None:
        first = self.repository.persist(request(received_at=BASE))
        retry = self.repository.persist(request(received_at=BASE + timedelta(seconds=30)))

        self.assertTrue(retry.replayed)
        self.assertEqual(first.receipt_id, retry.receipt_id)
        self.assertEqual(first.message_id, retry.message_id)
        receipt = self.database["ingress_receipts"].documents[0]
        self.assertEqual(BASE, receipt["received_at"])
        self.assertEqual(1, len(self.database["messages"].documents))

    def test_reused_event_or_idempotency_key_with_different_payload_fails_closed(self) -> None:
        self.repository.persist(request())
        variants = (
            request(text="Different payload"),
            request().model_copy(update={"source_language": "pl"}),
            request(
                identity=TrustedIdentityPin.from_trusted_email(
                    user_id="other-user",
                    email="other@example.test",
                )
            ),
            request(idempotency_key="different-key"),
            request(2, idempotency_key="idempotency-1"),
        )
        for variant in variants:
            with self.subTest(variant=variant), self.assertRaises(IngressIdempotencyConflict):
                self.repository.persist(variant)
        self.assertEqual(1, len(self.database["messages"].documents))

    def test_same_local_ids_are_isolated_across_tenants(self) -> None:
        tenant_a = self.repository.persist(request())
        tenant_b_repository = MongoIngressRepository(
            self.database,
            client=self.client,
            tenant_id="tenant-b",
            clock=self.clock,
        )
        tenant_b = tenant_b_repository.persist(request())

        self.assertEqual(tenant_a.receipt_id, tenant_b.receipt_id)
        self.assertEqual(tenant_a.message_id, tenant_b.message_id)
        self.assertEqual(tenant_a.conversation_id, tenant_b.conversation_id)
        self.assertEqual(2, len(self.database["messages"].documents))
        self.assertEqual(
            {"tenant-a", "tenant-b"},
            {item["tenant_id"] for item in self.database["messages"].documents},
        )

    def test_operator_shaped_lookup_is_rejected_before_query(self) -> None:
        with self.assertRaises(InvalidLookupKey):
            self.repository.get_receipt(
                source={"$ne": "test_chat"},
                source_event_id="event-1",
            )
        with self.assertRaises(InvalidLookupKey):
            self.repository.get_receipt(
                source="test_chat",
                source_event_id={"$gt": ""},
            )
        self.assertEqual([], self.database["ingress_receipts"].documents)

    def test_conversation_key_is_pinned_to_one_trusted_identity(self) -> None:
        self.repository.persist(request())
        other_identity = TrustedIdentityPin.from_trusted_email(
            user_id="other-user",
            email="other@example.test",
        )
        with self.assertRaises(ConversationBindingConflict):
            self.repository.persist(request(2, identity=other_identity))
        self.assertEqual(1, len(self.database["messages"].documents))
        self.assertEqual(1, self.database["conversations"].documents[0]["revision"])

    def test_cas_conflict_retries_then_commits_one_monotonic_sequence(self) -> None:
        self.repository.persist(request())
        self.database["conversations"].force_update_misses = 1
        result = self.repository.persist(request(2))

        self.assertEqual(2, result.conversation_revision)
        self.assertEqual(2, result.message_sequence)
        self.assertEqual(2, len(self.database["messages"].documents))
        self.assertEqual(2, self.database["conversations"].documents[0]["revision"])

    def test_exhausted_cas_conflict_is_typed_and_rolls_back(self) -> None:
        self.repository.persist(request())
        bounded_repository = MongoIngressRepository(
            self.database,
            client=self.client,
            tenant_id="tenant-a",
            max_retries=3,
            retry_base_delay=0,
            sleeper=lambda _: None,
            clock=self.clock,
        )
        self.database["conversations"].force_update_misses = 3
        with self.assertRaises(IngressConcurrencyError):
            bounded_repository.persist(request(2))
        self.assertEqual(1, len(self.database["messages"].documents))
        self.assertEqual(1, len(self.database["assembly_events"].documents))

    def test_bounded_exponential_backoff_is_injected_and_deterministic(self) -> None:
        self.repository.persist(request())
        delays: list[float] = []
        repository = MongoIngressRepository(
            self.database,
            client=self.client,
            tenant_id="tenant-a",
            max_retries=4,
            retry_base_delay=0.01,
            retry_max_delay=0.1,
            sleeper=delays.append,
            clock=self.clock,
        )
        self.database["conversations"].force_update_misses = 3

        result = repository.persist(request(2))

        self.assertEqual(2, result.message_sequence)
        self.assertEqual(3, len(delays))
        self.assertLess(delays[0], delays[1])
        self.assertLess(delays[1], delays[2])
        self.assertLessEqual(max(delays), 0.1)

    def test_raw_transient_exhaustion_is_always_mapped_to_typed_conflict(self) -> None:
        self.repository.persist(request())
        delays: list[float] = []
        repository = MongoIngressRepository(
            self.database,
            client=self.client,
            tenant_id="tenant-a",
            max_retries=3,
            retry_base_delay=0.001,
            retry_max_delay=0.01,
            sleeper=delays.append,
            clock=self.clock,
        )
        self.database["conversations"].transient_update_failures = 3

        with self.assertRaises(IngressConcurrencyError) as captured:
            repository.persist(request(2))

        self.assertIsInstance(captured.exception.__cause__, TransientTransactionFailure)
        self.assertEqual(2, len(delays))
        self.assertEqual(1, len(self.database["messages"].documents))

    def test_transaction_failure_rolls_back_binding_conversation_and_message(self) -> None:
        self.database["assembly_events"].fail_insert = True
        with self.assertRaisesRegex(RuntimeError, "injected assembly_events"):
            self.repository.persist(request())
        for collection in (
            "conversation_bindings",
            "conversations",
            "messages",
            "assembly_events",
            "ingress_receipts",
        ):
            self.assertEqual([], self.database[collection].documents, collection)

    def test_malformed_stored_receipt_and_event_fail_closed(self) -> None:
        result = self.repository.persist(request())
        self.database["ingress_receipts"].documents[0]["unexpected"] = True
        with self.assertRaises(MalformedIngressStorage):
            self.repository.get_receipt(source="test_chat", source_event_id="event-1")
        del self.database["ingress_receipts"].documents[0]["unexpected"]

        claimed = self.repository.claim_due_event(
            worker_id="worker-1",
            now=BASE,
            lease_until=BASE + timedelta(seconds=30),
        )
        self.assertEqual(result.assembly_event_id, claimed.event_id if claimed else None)
        self.database["assembly_events"].documents[0]["unexpected"] = True
        with self.assertRaises(MalformedIngressStorage):
            self.repository.renew_event_lease(
                event_id=result.assembly_event_id,
                worker_id="worker-1",
                now=BASE + timedelta(seconds=1),
                lease_until=BASE + timedelta(seconds=31),
            )

    def test_late_received_message_gets_monotonic_canonical_timestamp(self) -> None:
        self.clock.value = BASE + timedelta(seconds=5)
        self.repository.persist(request(received_at=BASE + timedelta(seconds=5)))
        self.clock.value = BASE + timedelta(seconds=6)
        second = self.repository.persist(request(2, received_at=BASE + timedelta(seconds=2)))

        messages = sorted(
            self.database["messages"].documents,
            key=lambda item: item["sequence"],
        )
        self.assertEqual(messages[0]["created_at"], messages[1]["created_at"])
        self.assertEqual(
            BASE + timedelta(seconds=2),
            self.database["ingress_receipts"].documents[1]["received_at"],
        )

        first_event = self.repository.claim_due_event(
            worker_id="worker-1",
            now=BASE + timedelta(seconds=6),
            lease_until=BASE + timedelta(seconds=30),
        )
        assert first_event is not None
        self.repository.apply_leased_event(
            event_id=first_event.event_id,
            worker_id="worker-1",
            observed_at=BASE + timedelta(seconds=6),
        )
        next_event = self.repository.claim_due_event(
            worker_id="worker-1",
            now=BASE + timedelta(seconds=6),
            lease_until=BASE + timedelta(seconds=30),
        )
        assert next_event is not None
        candidate = self.repository.apply_leased_event(
            event_id=next_event.event_id,
            worker_id="worker-1",
            observed_at=BASE + timedelta(seconds=6),
        )
        self.assertEqual(second.message_sequence, candidate.candidate.high_watermark)

    def test_two_fragments_become_one_restart_safe_turn_snapshot(self) -> None:
        self.clock.value = BASE
        self.repository.persist(request(1, text="when payout"))
        first_event = self.repository.claim_due_event(
            worker_id="event-worker",
            now=BASE,
            lease_until=BASE + timedelta(seconds=20),
        )
        assert first_event is not None
        first_candidate = self.repository.apply_leased_event(
            event_id=first_event.event_id,
            worker_id="event-worker",
            observed_at=BASE,
        )
        self.assertEqual(1, len(first_candidate.candidate.messages))

        self.clock.value = BASE + timedelta(seconds=1)
        self.repository.persist(request(2, text="and bonus?"))
        second_event = self.repository.claim_due_event(
            worker_id="event-worker",
            now=BASE + timedelta(seconds=1),
            lease_until=BASE + timedelta(seconds=20),
        )
        assert second_event is not None
        second_candidate = self.repository.apply_leased_event(
            event_id=second_event.event_id,
            worker_id="event-worker",
            observed_at=BASE + timedelta(seconds=1),
        )
        self.assertEqual(first_candidate.turn_id, second_candidate.turn_id)
        self.assertEqual(2, len(second_candidate.candidate.messages))
        self.assertEqual("when payout\nand bonus?", second_candidate.candidate.text)
        self.assertIsNone(
            self.repository.claim_due_candidate(
                worker_id="too-early-worker",
                now=BASE + timedelta(seconds=2),
                lease_until=BASE + timedelta(seconds=20),
            )
        )

        due_at = BASE + timedelta(seconds=3)
        claimed_candidate = self.repository.claim_due_candidate(
            worker_id="candidate-worker",
            now=due_at,
            lease_until=due_at + timedelta(seconds=20),
        )
        assert claimed_candidate is not None
        closed = evaluate_candidate(claimed_candidate.candidate, observed_at=due_at)
        snapshot = snapshot_candidate(closed)
        completed = self.repository.complete_with_turn(
            worker_id="candidate-worker",
            candidate=closed,
            snapshot=snapshot,
            completed_at=due_at + timedelta(milliseconds=1),
        )

        self.assertEqual(snapshot.turn_id, completed.snapshot_id)
        self.assertEqual(1, len(self.database["turn_snapshots"].documents))
        self.assertEqual(2, len(snapshot.message_ids))
        self.assertIsNone(
            self.repository.claim_due_candidate(
                worker_id="other-worker",
                now=due_at + timedelta(seconds=30),
                lease_until=due_at + timedelta(seconds=60),
            )
        )

    def test_expired_candidate_lease_is_reclaimable_after_restart(self) -> None:
        self.repository.persist(request())
        event = self.repository.claim_due_event(
            worker_id="event-worker",
            now=BASE,
            lease_until=BASE + timedelta(seconds=10),
        )
        assert event is not None
        self.repository.apply_leased_event(
            event_id=event.event_id,
            worker_id="event-worker",
            observed_at=BASE,
        )
        due_at = BASE + timedelta(seconds=2)
        first = self.repository.claim_due_candidate(
            worker_id="dead-worker",
            now=due_at,
            lease_until=due_at + timedelta(seconds=1),
        )
        assert first is not None
        reclaimed = self.repository.claim_due_candidate(
            worker_id="replacement-worker",
            now=due_at + timedelta(seconds=1),
            lease_until=due_at + timedelta(seconds=10),
        )
        self.assertEqual(first.turn_id, reclaimed.turn_id if reclaimed else None)
        self.assertEqual(
            "replacement-worker",
            reclaimed.lease_owner if reclaimed else None,
        )

    def test_event_first_worker_recovers_expired_candidate_lease_without_starvation(
        self,
    ) -> None:
        self.clock.value = BASE
        self.repository.persist(request(1, text="when payout"))
        worker = TurnAssemblyWorker(
            self.repository,
            worker_id="active-worker",
            retry_delay=timedelta(seconds=1),
        )
        first = worker.process_once(BASE)
        self.assertEqual(TurnAssemblyTickDisposition.EVENT_APPLIED, first.disposition)

        crashed_claim = self.repository.claim_due_candidate(
            worker_id="crashed-worker",
            now=BASE + timedelta(seconds=2),
            lease_until=BASE + timedelta(seconds=3),
        )
        assert crashed_claim is not None
        self.clock.value = BASE + timedelta(seconds=2)
        self.repository.persist(
            request(
                2,
                text="and bonus?",
                received_at=BASE + timedelta(seconds=1),
            )
        )

        live_lease_tick = worker.process_once(BASE + timedelta(seconds=2.5))
        self.assertEqual(
            TurnAssemblyTickDisposition.RETRY_SCHEDULED,
            live_lease_tick.disposition,
        )
        candidate_document = self.database["turn_candidates"].documents[0]
        self.assertEqual("crashed-worker", candidate_document["lease_owner"])

        recovered_tick = worker.process_once(BASE + timedelta(seconds=3.5))
        self.assertEqual(
            TurnAssemblyTickDisposition.EVENT_APPLIED,
            recovered_tick.disposition,
        )
        self.assertNotIn("lease_owner", self.database["turn_candidates"].documents[0])

        completed_tick = worker.process_once(BASE + timedelta(seconds=3.5))
        self.assertEqual(
            TurnAssemblyTickDisposition.TURN_COMPLETED,
            completed_tick.disposition,
        )
        self.assertEqual(1, len(self.database["turn_snapshots"].documents))

    def test_pending_later_event_fences_snapshot_and_candidate_can_be_released(self) -> None:
        self.clock.value = BASE
        self.repository.persist(request(1, text="when payout"))
        first_event = self.repository.claim_due_event(
            worker_id="event-worker",
            now=BASE,
            lease_until=BASE + timedelta(seconds=20),
        )
        assert first_event is not None
        self.repository.apply_leased_event(
            event_id=first_event.event_id,
            worker_id="event-worker",
            observed_at=BASE,
        )
        self.clock.value = BASE + timedelta(seconds=1)
        self.repository.persist(request(2, text="and bonus?"))

        due_at = BASE + timedelta(seconds=2)
        claimed = self.repository.claim_due_candidate(
            worker_id="candidate-worker",
            now=due_at,
            lease_until=due_at + timedelta(seconds=20),
        )
        assert claimed is not None
        closed = evaluate_candidate(claimed.candidate, observed_at=due_at)
        with self.assertRaises(IngressConcurrencyError):
            self.repository.complete_with_turn(
                worker_id="candidate-worker",
                candidate=closed,
                snapshot=snapshot_candidate(closed),
                completed_at=due_at + timedelta(milliseconds=1),
            )
        self.assertEqual([], self.database["turn_snapshots"].documents)

        released = self.repository.release_candidate_lease(
            turn_id=claimed.turn_id,
            worker_id="candidate-worker",
            now=due_at + timedelta(milliseconds=2),
            due_at=due_at + timedelta(seconds=1),
        )
        self.assertIsNone(released.lease_owner)
        self.assertEqual(due_at + timedelta(seconds=1), released.available_at)

    def test_rollover_closed_turn_can_snapshot_after_later_event_is_applied(self) -> None:
        self.clock.value = BASE
        self.repository.persist(request(1, text="first turn"))
        first_event = self.repository.claim_due_event(
            worker_id="event-worker",
            now=BASE,
            lease_until=BASE + timedelta(seconds=20),
        )
        assert first_event is not None
        first = self.repository.apply_leased_event(
            event_id=first_event.event_id,
            worker_id="event-worker",
            observed_at=BASE,
        )

        self.clock.value = BASE + timedelta(seconds=3)
        self.repository.persist(
            request(2, text="second turn", received_at=BASE + timedelta(seconds=3))
        )
        second_event = self.repository.claim_due_event(
            worker_id="event-worker",
            now=BASE + timedelta(seconds=3),
            lease_until=BASE + timedelta(seconds=20),
        )
        assert second_event is not None
        second = self.repository.apply_leased_event(
            event_id=second_event.event_id,
            worker_id="event-worker",
            observed_at=BASE + timedelta(seconds=3),
        )
        self.assertNotEqual(first.turn_id, second.turn_id)

        old_turn = next(
            item
            for item in self.database["turn_candidates"].documents
            if item["turn_id"] == first.turn_id
        )
        old_candidate = candidate_record_from_document(old_turn)
        self.assertEqual("closed", old_candidate.candidate.status.value)
        claimed = self.repository.claim_due_candidate(
            worker_id="candidate-worker",
            now=BASE + timedelta(seconds=3),
            lease_until=BASE + timedelta(seconds=20),
        )
        assert claimed is not None
        snapshot = snapshot_candidate(claimed.candidate)
        completed = self.repository.complete_with_turn(
            worker_id="candidate-worker",
            candidate=claimed.candidate,
            snapshot=snapshot,
            completed_at=BASE + timedelta(seconds=3, milliseconds=1),
        )
        self.assertEqual(snapshot.turn_id, completed.snapshot_id)
        self.assertEqual(2, self.database["conversations"].documents[0]["revision"])

    def test_release_event_rejects_past_due_time(self) -> None:
        persisted = self.repository.persist(request())
        event = self.repository.claim_due_event(
            worker_id="worker-1",
            now=BASE,
            lease_until=BASE + timedelta(seconds=20),
        )
        assert event is not None
        with self.assertRaisesRegex(ValueError, "due_at cannot precede now"):
            self.repository.release_event(
                event_id=persisted.assembly_event_id,
                worker_id="worker-1",
                now=BASE + timedelta(seconds=2),
                due_at=BASE + timedelta(seconds=1),
            )

    def test_authoritative_ingress_codecs_round_trip_real_bson(self) -> None:
        self.repository.persist(request())
        decoders = {
            "conversation_bindings": binding_from_document,
            "ingress_receipts": receipt_from_document,
            "assembly_events": assembly_event_from_document,
        }
        for collection, decoder in decoders.items():
            payload = self.database[collection].documents[0]
            restored = decoder(
                BSON.encode(payload).decode(codec_options=CodecOptions(tz_aware=True, tzinfo=UTC))
            )
            self.assertEqual(
                ingress_document_payload(restored),
                {key: value for key, value in payload.items() if key != "_id"},
                collection,
            )

        event = self.repository.claim_due_event(
            worker_id="worker-1",
            now=BASE,
            lease_until=BASE + timedelta(seconds=20),
        )
        assert event is not None
        self.repository.apply_leased_event(
            event_id=event.event_id,
            worker_id="worker-1",
            observed_at=BASE,
        )
        candidate_payload = self.database["turn_candidates"].documents[0]
        restored_candidate = candidate_record_from_document(
            BSON.encode(candidate_payload).decode(
                codec_options=CodecOptions(tz_aware=True, tzinfo=UTC)
            )
        )
        self.assertEqual("open", restored_candidate.candidate.status.value)


if __name__ == "__main__":
    unittest.main()
