from __future__ import annotations

import unittest
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from typing import Any, cast

from intent_platform.application.conversation_model_input import (
    ConversationMessageRole,
    ConversationModelInput,
    ConversationModelInputError,
)
from intent_platform.domain.context import TurnSnapshot
from intent_platform.domain.enums import ReceiptStatus, TurnCloseReason
from intent_platform.storage.business_codec import business_document_payload
from intent_platform.storage.mongo_conversation_model_input import (
    MongoConversationModelInputReader,
)
from intent_platform.storage.run_codec import run_document_payload

from tests.unit.test_mongo_inspection import _receipt_backed_delivery_records

TENANT = "tenant-a"
CONVERSATION = "conversation-1"
USER = "user-1"
NOW = datetime(2026, 8, 25, 10, 0, tzinfo=UTC)
_MISSING = object()


class _Collection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.calls: list[tuple[dict[str, object], dict[str, object]]] = []
        self.failure: Exception | None = None

    def find(self, query: dict[str, object], **kwargs: object) -> list[dict[str, Any]]:
        self.calls.append((query, dict(kwargs)))
        if self.failure is not None:
            raise self.failure
        values = [dict(document) for document in self.documents if _matches(document, query)]
        sort = cast(list[tuple[str, int]], kwargs.get("sort", []))
        for field, direction in reversed(sort):
            values.sort(
                key=partial(_sort_value, field=field),
                reverse=direction < 0,
            )
        limit = kwargs.get("limit")
        assert isinstance(limit, int)
        return values[:limit]


class _Database:
    def __init__(self) -> None:
        self.collections: dict[str, _Collection] = {}

    def __getitem__(self, name: str) -> _Collection:
        return self.collections.setdefault(name, _Collection())


def _matches(document: Mapping[str, Any], query: Mapping[str, object]) -> bool:
    for field, expected in query.items():
        if field == "$or":
            assert isinstance(expected, list)
            if not any(_matches(document, branch) for branch in expected):
                return False
            continue
        actual = _nested_value(document, field)
        if isinstance(expected, dict):
            for operator, operand in expected.items():
                if operator == "$in" and actual not in operand:
                    return False
                if operator == "$gte" and not actual >= operand:
                    return False
                if operator == "$lte" and not actual <= operand:
                    return False
                if operator == "$lt" and not actual < operand:
                    return False
                if operator == "$exists" and (actual is not _MISSING) is not operand:
                    return False
                if operator == "$ne" and actual == operand:
                    return False
            continue
        if actual != expected:
            return False
    return True


def _nested_value(document: Mapping[str, Any], field: str) -> object:
    value: object = document
    for part in field.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return _MISSING
        value = value[part]
    return value


def _sort_value(document: Mapping[str, Any], *, field: str) -> Any:
    return document.get(field)


def _provenance(seed: str = "a") -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "idempotency_key": f"delivery-{seed}",
        "content_fingerprint": seed * 64,
        "minimum_conversation_revision": 1,
        "before_conversation_revision": 1,
        "after_conversation_revision": 2,
    }


def _message(
    sequence: int,
    *,
    text: str,
    direction: str = "inbound",
    message_id: str | None = None,
    tenant_id: str = TENANT,
    conversation_id: str = CONVERSATION,
    user_id: str = USER,
    delivery_provenance: object = ...,
) -> dict[str, object]:
    document: dict[str, object] = {
        "tenant_id": tenant_id,
        "message_id": message_id or f"message-{sequence}",
        "conversation_id": conversation_id,
        "user_id": user_id,
        "sequence": sequence,
        "direction": direction,
        "text": text,
        "language": "pl",
        "source_event_id": f"event-{sequence}" if direction == "inbound" else None,
        "created_at": NOW,
    }
    if delivery_provenance is not ...:
        document["delivery_provenance"] = delivery_provenance
    return document


def _snapshot(
    *,
    message_ids: tuple[str, ...],
    texts: tuple[str, ...],
    high_watermark: int,
    tenant_id: str = TENANT,
    closed_at: datetime = NOW,
) -> TurnSnapshot:
    return TurnSnapshot(
        tenant_id=tenant_id,
        conversation_id=CONVERSATION,
        turn_id=f"turn-{high_watermark}",
        conversation_revision=high_watermark,
        high_watermark=high_watermark,
        message_ids=message_ids,
        text="\n".join(texts),
        closed_at=closed_at,
        close_reason=TurnCloseReason.QUIET_WINDOW,
    )


def _reader(database: _Database) -> MongoConversationModelInputReader:
    return MongoConversationModelInputReader(
        database,
        tenant_id=TENANT,
        max_time_ms=321,
    )


def _delivery_documents(
    status: ReceiptStatus | None,
) -> tuple[dict[str, object], dict[str, object]]:
    _, run, message = _receipt_backed_delivery_records(
        child_receipt_status=status,
        include_message=status == ReceiptStatus.COMPLETED,
    )
    if message is None:
        _, _, completed_message = _receipt_backed_delivery_records(
            child_receipt_status=ReceiptStatus.COMPLETED,
            include_message=True,
        )
        assert completed_message is not None
        message = completed_message
    message_document = business_document_payload(message)
    message_document["sequence"] = 1
    run_document = run_document_payload(run)
    if status == ReceiptStatus.COMPLETED:
        run_document["receipt_visible_from_sequence"] = 2
    return run_document, message_document


def _proof_case(
    *,
    status: ReceiptStatus | None,
    run_document: dict[str, object] | None = None,
    message_document: dict[str, object] | None = None,
    closed_at: datetime = NOW,
) -> tuple[_Database, ConversationModelInput]:
    stored_run, stored_message = _delivery_documents(status)
    if run_document is not None:
        stored_run = run_document
    if message_document is not None:
        stored_message = message_document
    database = _Database()
    database["runs"].documents.append(deepcopy(stored_run))
    database["messages"].documents.extend(
        [deepcopy(stored_message), _message(2, text="current")]
    )
    model_input = _reader(database).model_input_for(
        snapshot=_snapshot(
            message_ids=("message-2",),
            texts=("current",),
            high_watermark=2,
            closed_at=closed_at,
        ),
        subject_id=USER,
        expected_response_language="pl",
    )
    return database, model_input


class MongoConversationModelInputReaderTests(unittest.TestCase):
    def test_builds_exact_turn_and_only_receipt_backed_history(self) -> None:
        database = _Database()
        proof_run, proof_message = _delivery_documents(ReceiptStatus.COMPLETED)
        delivered_text = cast(str, proof_message["text"])
        proof_message["sequence"] = 2
        proof_run["receipt_visible_from_sequence"] = 3
        database["runs"].documents.append(proof_run)
        database["messages"].documents.extend(
            [
                _message(1, text="Poprosiłem o bonus"),
                proof_message,
                _message(3, text="internal", direction="system"),
                _message(4, text="composed only", direction="outbound"),
                _message(5, text="Kiedy go dostanę?"),
            ]
        )

        model_input = _reader(database).model_input_for(
            snapshot=_snapshot(
                message_ids=("message-5",),
                texts=("Kiedy go dostanę?",),
                high_watermark=5,
            ),
            subject_id=USER,
            expected_response_language="pl",
        )

        self.assertEqual(
            (
                (ConversationMessageRole.USER, "Poprosiłem o bonus"),
                (ConversationMessageRole.ASSISTANT, delivered_text),
            ),
            tuple((message.role, message.text) for message in model_input.history),
        )
        self.assertEqual(
            (("message-5", "Kiedy go dostanę?"),),
            tuple(
                (message.message_id, message.text)
                for message in model_input.current_user_turn
            ),
        )
        current_query, current_options = database["messages"].calls[0]
        self.assertEqual(TENANT, current_query["tenant_id"])
        self.assertEqual(CONVERSATION, current_query["conversation_id"])
        self.assertEqual(USER, current_query["user_id"])
        self.assertEqual({"$gte": 5, "$lte": 5}, current_query["sequence"])
        self.assertEqual(321, current_options["max_time_ms"])
        inbound_query, inbound_options = database["messages"].calls[1]
        self.assertEqual(TENANT, inbound_query["tenant_id"])
        self.assertEqual({"$lt": 5}, inbound_query["sequence"])
        self.assertEqual("inbound", inbound_query["direction"])
        self.assertEqual(10, inbound_options["limit"])
        self.assertEqual([("sequence", -1), ("message_id", 1)], inbound_options["sort"])
        outbound_query, outbound_options = database["messages"].calls[2]
        self.assertEqual("outbound", outbound_query["direction"])
        self.assertEqual(
            {"$exists": True, "$ne": None},
            outbound_query["delivery_provenance"],
        )
        self.assertEqual(101, outbound_options["limit"])
        proof_query, proof_options = database["runs"].calls[0]
        self.assertEqual(TENANT, proof_query["tenant_id"])
        self.assertEqual(CONVERSATION, proof_query["conversation_id"])
        self.assertEqual(USER, proof_query["context.subject_id"])
        self.assertEqual("store_reply", proof_query["command.action"])
        self.assertEqual(2, proof_options["limit"])

    def test_outbound_history_requires_a_completed_matching_receipt(self) -> None:
        cases = (
            ("message written but receipt missing", None),
            ("receipt pending reconciliation", ReceiptStatus.AMBIGUOUS),
            ("receipt failed", ReceiptStatus.FAILED),
        )

        for label, status in cases:
            with self.subTest(label=label):
                _, model_input = _proof_case(status=status)

                self.assertEqual((), model_input.history)

    def test_foreign_and_mismatched_delivery_proof_is_excluded(self) -> None:
        valid_run, valid_message = _delivery_documents(ReceiptStatus.COMPLETED)
        foreign_run = deepcopy(valid_run)
        foreign_run["tenant_id"] = "tenant-b"
        _, foreign_input = _proof_case(
            status=ReceiptStatus.COMPLETED,
            run_document=foreign_run,
            message_document=valid_message,
        )

        mismatched_message = deepcopy(valid_message)
        provenance = cast(dict[str, object], mismatched_message["delivery_provenance"])
        provenance["before_conversation_revision"] = (
            cast(int, provenance["before_conversation_revision"]) + 1
        )
        provenance["after_conversation_revision"] = (
            cast(int, provenance["after_conversation_revision"]) + 1
        )
        _, mismatched_input = _proof_case(
            status=ReceiptStatus.COMPLETED,
            run_document=valid_run,
            message_document=mismatched_message,
        )

        self.assertEqual((), foreign_input.history)
        self.assertEqual((), mismatched_input.history)

    def test_valid_completed_receipt_admits_the_exact_outbound_message(self) -> None:
        _, message = _delivery_documents(ReceiptStatus.COMPLETED)
        _, model_input = _proof_case(status=ReceiptStatus.COMPLETED)

        self.assertEqual(
            ((ConversationMessageRole.ASSISTANT, message["text"]),),
            tuple((item.role, item.text) for item in model_input.history),
        )

    def test_legacy_completed_v2_receipt_uses_the_documented_next_sequence_fence(
        self,
    ) -> None:
        run, message = _delivery_documents(ReceiptStatus.COMPLETED)
        run["schema_version"] = "2.0"
        run.pop("receipt_visible_from_sequence")

        _, model_input = _proof_case(
            status=ReceiptStatus.COMPLETED,
            run_document=run,
            message_document=message,
        )

        self.assertEqual(
            ((ConversationMessageRole.ASSISTANT, message["text"]),),
            tuple((item.role, item.text) for item in model_input.history),
        )

    def test_v3_completed_receipt_without_visibility_fence_fails_closed(self) -> None:
        run, message = _delivery_documents(ReceiptStatus.COMPLETED)
        run.pop("receipt_visible_from_sequence")

        with self.assertRaisesRegex(
            ConversationModelInputError,
            "stored delivery proof is invalid",
        ):
            _proof_case(
                status=ReceiptStatus.COMPLETED,
                run_document=run,
                message_document=message,
            )

    def test_receipt_visibility_fence_after_the_snapshot_is_excluded(self) -> None:
        run, message = _delivery_documents(ReceiptStatus.COMPLETED)
        run["receipt_visible_from_sequence"] = 3
        _, model_input = _proof_case(
            status=ReceiptStatus.COMPLETED,
            run_document=run,
            message_document=message,
        )

        self.assertEqual((), model_input.history)

    def test_late_receipt_persistence_cannot_change_the_same_sealed_snapshot(self) -> None:
        stored_run, stored_message = _delivery_documents(ReceiptStatus.COMPLETED)
        stored_run["receipt_visible_from_sequence"] = 3
        database = _Database()
        database["messages"].documents.extend(
            [deepcopy(stored_message), _message(2, text="current")]
        )
        snapshot = _snapshot(
            message_ids=("message-2",),
            texts=("current",),
            high_watermark=2,
        )

        before_recovery = _reader(database).model_input_for(
            snapshot=snapshot,
            subject_id=USER,
            expected_response_language="pl",
        )
        database["runs"].documents.append(deepcopy(stored_run))
        after_recovery = _reader(database).model_input_for(
            snapshot=snapshot,
            subject_id=USER,
            expected_response_language="pl",
        )

        self.assertEqual((), before_recovery.history)
        self.assertEqual((), after_recovery.history)

    def test_unproven_outbound_candidates_do_not_starve_older_inbound_history(self) -> None:
        database = _Database()
        database["messages"].documents.append(_message(1, text="older user context"))
        database["messages"].documents.extend(
            _message(
                sequence,
                text=f"unproven-{sequence}",
                direction="outbound",
                delivery_provenance=_provenance(format(sequence, "x")),
            )
            for sequence in range(2, 12)
        )
        database["messages"].documents.append(_message(12, text="current"))

        model_input = _reader(database).model_input_for(
            snapshot=_snapshot(
                message_ids=("message-12",),
                texts=("current",),
                high_watermark=12,
            ),
            subject_id=USER,
            expected_response_language="pl",
        )

        self.assertEqual(
            ("older user context",),
            tuple(message.text for message in model_input.history),
        )

    def test_a_new_conversation_has_empty_history_without_a_second_query(self) -> None:
        database = _Database()
        database["messages"].documents.append(_message(1, text="Hej"))

        model_input = _reader(database).model_input_for(
            snapshot=_snapshot(
                message_ids=("message-1",),
                texts=("Hej",),
                high_watermark=1,
            ),
            subject_id=USER,
            expected_response_language="pl",
        )

        self.assertEqual((), model_input.history)
        self.assertEqual(1, len(database["messages"].calls))

    def test_a_multi_message_turn_is_rebuilt_in_sequence_order(self) -> None:
        database = _Database()
        database["messages"].documents.extend(
            [
                _message(2, text="drugi", message_id="message-b"),
                _message(1, text="pierwszy", message_id="message-a"),
            ]
        )

        model_input = _reader(database).model_input_for(
            snapshot=_snapshot(
                message_ids=("message-a", "message-b"),
                texts=("pierwszy", "drugi"),
                high_watermark=2,
            ),
            subject_id=USER,
            expected_response_language="pl",
        )

        self.assertEqual(
            ("message-a", "message-b"),
            tuple(message.message_id for message in model_input.current_user_turn),
        )

    def test_current_turn_must_match_every_snapshot_fence(self) -> None:
        def assert_rejected(
            documents: list[dict[str, object]],
            snapshot: TurnSnapshot,
        ) -> None:
            database = _Database()
            database["messages"].documents.extend(documents)
            with self.assertRaises(ConversationModelInputError):
                _reader(database).model_input_for(
                    snapshot=snapshot,
                    subject_id=USER,
                    expected_response_language="pl",
                )

        cases: tuple[tuple[str, list[dict[str, object]], TurnSnapshot], ...] = (
            (
                "missing message",
                [],
                _snapshot(
                    message_ids=("message-1",), texts=("Hej",), high_watermark=1
                ),
            ),
            (
                "non-inbound message",
                [_message(1, text="Hej", direction="system")],
                _snapshot(
                    message_ids=("message-1",), texts=("Hej",), high_watermark=1
                ),
            ),
            (
                "drifted text",
                [_message(1, text="Changed")],
                _snapshot(
                    message_ids=("message-1",), texts=("Original",), high_watermark=1
                ),
            ),
            (
                "drifted id order",
                [_message(1, text="one"), _message(2, text="two")],
                _snapshot(
                    message_ids=("message-2", "message-1"),
                    texts=("two", "one"),
                    high_watermark=2,
                ),
            ),
            (
                "wrong subject",
                [_message(1, text="Hej", user_id="user-2")],
                _snapshot(
                    message_ids=("message-1",), texts=("Hej",), high_watermark=1
                ),
            ),
        )
        for label, documents, snapshot in cases:
            with self.subTest(label=label):
                assert_rejected(documents, snapshot)

    def test_a_cross_tenant_snapshot_is_rejected_before_storage(self) -> None:
        database = _Database()

        with self.assertRaisesRegex(
            ConversationModelInputError,
            "crossed the repository tenant",
        ):
            _reader(database).model_input_for(
                snapshot=_snapshot(
                    message_ids=("message-1",),
                    texts=("Hej",),
                    high_watermark=1,
                    tenant_id="tenant-b",
                ),
                subject_id=USER,
                expected_response_language="pl",
            )

        self.assertEqual([], database["messages"].calls)

    def test_history_is_the_newest_whole_message_suffix_within_raw_limit(self) -> None:
        database = _Database()
        database["messages"].documents.extend(
            [
                _message(1, text="old-but-small"),
                _message(2, text="a" * 6_001),
                _message(3, text="b" * 6_000),
                _message(4, text="current"),
            ]
        )

        model_input = _reader(database).model_input_for(
            snapshot=_snapshot(
                message_ids=("message-4",), texts=("current",), high_watermark=4
            ),
            subject_id=USER,
            expected_response_language="pl",
        )

        self.assertEqual(("b" * 6_000,), tuple(item.text for item in model_input.history))

    def test_history_is_capped_to_the_ten_newest_messages(self) -> None:
        database = _Database()
        database["messages"].documents.extend(
            [_message(sequence, text=str(sequence)) for sequence in range(1, 14)]
        )

        model_input = _reader(database).model_input_for(
            snapshot=_snapshot(
                message_ids=("message-13",), texts=("13",), high_watermark=13
            ),
            subject_id=USER,
            expected_response_language="pl",
        )

        self.assertEqual(
            tuple(str(sequence) for sequence in range(3, 13)),
            tuple(item.text for item in model_input.history),
        )

    def test_canonical_limit_drops_oldest_history_without_truncating_current(self) -> None:
        database = _Database()
        history_text = "\\" * 6_000
        current_text = "\\" * 12_000
        database["messages"].documents.extend(
            [
                _message(1, text=history_text),
                _message(2, text=current_text),
            ]
        )

        model_input = _reader(database).model_input_for(
            snapshot=_snapshot(
                message_ids=("message-2",), texts=(current_text,), high_watermark=2
            ),
            subject_id=USER,
            expected_response_language="pl",
        )

        self.assertEqual((), model_input.history)
        self.assertEqual(current_text, model_input.current_user_turn[0].text)
        self.assertLessEqual(len(model_input.canonical_json()), 32_000)

    def test_invalid_delivery_provenance_fails_closed(self) -> None:
        database = _Database()
        malformed = _provenance()
        malformed["content_fingerprint"] = "not-a-fingerprint"
        database["messages"].documents.extend(
            [
                _message(
                    1,
                    text="reply",
                    direction="outbound",
                    delivery_provenance=malformed,
                ),
                _message(2, text="current"),
            ]
        )

        with self.assertRaisesRegex(
            ConversationModelInputError,
            "stored conversation message is invalid",
        ):
            _reader(database).model_input_for(
                snapshot=_snapshot(
                    message_ids=("message-2",), texts=("current",), high_watermark=2
                ),
                subject_id=USER,
                expected_response_language="pl",
            )

    def test_driver_and_contract_errors_are_reported_as_model_input_errors(self) -> None:
        database = _Database()
        database["messages"].failure = RuntimeError("mongo is unavailable")
        snapshot = _snapshot(
            message_ids=("message-1",), texts=("Hej",), high_watermark=1
        )

        with self.assertRaises(ConversationModelInputError) as driver_failure:
            _reader(database).model_input_for(
                snapshot=snapshot,
                subject_id=USER,
                expected_response_language="pl",
            )
        self.assertIsInstance(driver_failure.exception.__cause__, RuntimeError)

        malformed_database = _Database()
        malformed_database["messages"].documents.append(
            _message(1, text="Hej") | {"language": "not-a-language"}
        )
        with self.assertRaises(ConversationModelInputError):
            _reader(malformed_database).model_input_for(
                snapshot=snapshot,
                subject_id=USER,
                expected_response_language="pl",
            )


if __name__ == "__main__":
    unittest.main()
