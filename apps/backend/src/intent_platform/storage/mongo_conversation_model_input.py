from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol, cast

from pydantic import ValidationError

from intent_platform.application.conversation_model_input import (
    ConversationHistoryMessage,
    ConversationMessageRole,
    ConversationModelInput,
    ConversationModelInputError,
    ConversationTurnMessage,
    build_conversation_model_input,
)
from intent_platform.domain.context import TurnSnapshot
from intent_platform.storage.business_codec import message_from_document
from intent_platform.storage.business_models import BusinessMessageRecord, MessageDirection
from intent_platform.storage.delivery_proof import matches_completed_store_reply
from intent_platform.storage.run_codec import run_record_from_document
from intent_platform.storage.run_models import RunRecord
from intent_platform.storage.tenant import (
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_MESSAGES = "messages"
_RUNS = "runs"
_MAX_HISTORY_MESSAGES = 10
_MAX_HISTORY_CHARACTERS = 12_000
_MAX_OUTBOUND_PROOF_CANDIDATES = 100


class _Collection(Protocol):
    def find(self, query: dict[str, object], **kwargs: object) -> Any: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class MongoConversationModelInputReader:
    """Build a bounded model envelope from one tenant's persisted transcript.

    The sealed snapshot remains the authority for the current turn. Historical
    assistant text is admitted only when its provenance matches the exact
    completed StoreReply command and receipt persisted for that delivery.
    """

    def __init__(
        self,
        database: _Database,
        *,
        tenant_id: str,
        max_time_ms: int = 5_000,
    ) -> None:
        if type(max_time_ms) is not int or not 1 <= max_time_ms <= 30_000:
            raise ValueError("max_time_ms must be between 1 and 30000")
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)
        self._max_time_ms = max_time_ms

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def model_input_for(
        self,
        *,
        snapshot: TurnSnapshot,
        subject_id: str,
        expected_response_language: str,
    ) -> ConversationModelInput:
        """Read and validate the exact current turn plus its bounded history."""

        try:
            return self._model_input_for(
                snapshot=snapshot,
                subject_id=subject_id,
                expected_response_language=expected_response_language,
            )
        except ConversationModelInputError:
            raise
        except Exception as exc:
            raise ConversationModelInputError(
                "conversation model input is unavailable"
            ) from exc

    def _model_input_for(
        self,
        *,
        snapshot: TurnSnapshot,
        subject_id: str,
        expected_response_language: str,
    ) -> ConversationModelInput:
        if not isinstance(snapshot, TurnSnapshot):
            raise ConversationModelInputError("turn snapshot is invalid")
        if snapshot.tenant_id != self._tenant_id:
            raise ConversationModelInputError(
                "turn snapshot crossed the repository tenant"
            )
        safe_subject_id = require_opaque_lookup_id(subject_id, field_name="subject_id")
        first_sequence = snapshot.high_watermark - len(snapshot.message_ids) + 1
        if first_sequence < 1:
            raise ConversationModelInputError(
                "turn snapshot message count exceeds its high watermark"
            )

        current_records = self._current_records(
            snapshot=snapshot,
            subject_id=safe_subject_id,
            first_sequence=first_sequence,
        )
        current_turn = self._validate_current_turn(
            records=current_records,
            snapshot=snapshot,
            subject_id=safe_subject_id,
            first_sequence=first_sequence,
        )
        inbound_history, outbound_probe = self._history_records(
            snapshot=snapshot,
            subject_id=safe_subject_id,
            before_sequence=first_sequence,
        )
        all_candidates = inbound_history + outbound_probe
        self._validate_history_candidates(
            records=all_candidates,
            snapshot=snapshot,
            subject_id=safe_subject_id,
            before_sequence=first_sequence,
        )
        delivery_proofs = self._delivery_proofs(
            records=outbound_probe,
            snapshot=snapshot,
            subject_id=safe_subject_id,
        )
        outbound_history = outbound_probe[:_MAX_OUTBOUND_PROOF_CANDIDATES]
        if len(outbound_probe) > _MAX_OUTBOUND_PROOF_CANDIDATES:
            valid_outbound_count = sum(
                _history_message(
                    record,
                    delivery_proofs=delivery_proofs,
                    visible_by_sequence=snapshot.high_watermark,
                    tenant_id=self._tenant_id,
                )
                is not None
                for record in outbound_history
            )
            if valid_outbound_count < _MAX_HISTORY_MESSAGES:
                raise ConversationModelInputError(
                    "conversation history exceeds the bounded delivery-proof scan"
                )
        history = self._bounded_history(
            records=inbound_history + outbound_history,
            snapshot=snapshot,
            subject_id=safe_subject_id,
            before_sequence=first_sequence,
            delivery_proofs=delivery_proofs,
        )
        return build_conversation_model_input(
            expected_response_language=expected_response_language,
            history=history,
            current_user_turn=current_turn,
        )

    def _current_records(
        self,
        *,
        snapshot: TurnSnapshot,
        subject_id: str,
        first_sequence: int,
    ) -> tuple[BusinessMessageRecord, ...]:
        documents = self._find(
            _MESSAGES,
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": snapshot.conversation_id,
                    "user_id": subject_id,
                    "message_id": {"$in": list(snapshot.message_ids)},
                    "sequence": {
                        "$gte": first_sequence,
                        "$lte": snapshot.high_watermark,
                    },
                },
            ),
            sort=[("sequence", 1), ("message_id", 1)],
            limit=len(snapshot.message_ids),
        )
        return tuple(self._decode(document) for document in documents)

    def _history_records(
        self,
        *,
        snapshot: TurnSnapshot,
        subject_id: str,
        before_sequence: int,
    ) -> tuple[
        tuple[BusinessMessageRecord, ...],
        tuple[BusinessMessageRecord, ...],
    ]:
        if before_sequence == 1:
            return (), ()
        inbound_documents = self._find(
            _MESSAGES,
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": snapshot.conversation_id,
                    "user_id": subject_id,
                    "sequence": {"$lt": before_sequence},
                    "direction": MessageDirection.INBOUND.value,
                },
            ),
            sort=[("sequence", -1), ("message_id", 1)],
            limit=_MAX_HISTORY_MESSAGES,
        )
        outbound_documents = self._find(
            _MESSAGES,
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": snapshot.conversation_id,
                    "user_id": subject_id,
                    "sequence": {"$lt": before_sequence},
                    "direction": MessageDirection.OUTBOUND.value,
                    "delivery_provenance": {"$exists": True, "$ne": None},
                },
            ),
            sort=[("sequence", -1), ("message_id", 1)],
            limit=_MAX_OUTBOUND_PROOF_CANDIDATES + 1,
        )
        return (
            tuple(self._decode(document) for document in inbound_documents),
            tuple(self._decode(document) for document in outbound_documents),
        )

    def _delivery_proofs(
        self,
        *,
        records: tuple[BusinessMessageRecord, ...],
        snapshot: TurnSnapshot,
        subject_id: str,
    ) -> dict[str, RunRecord]:
        """Load bounded StoreReply proof candidates for historical outbound text.

        Missing, non-completed, foreign, or non-matching proof is handled by
        excluding that assistant message.  A malformed or duplicate proof
        record is repository corruption and fails the complete contextual read
        closed rather than making a non-deterministic choice.
        """

        idempotency_keys = {
            provenance.idempotency_key
            for record in records
            if record.direction == MessageDirection.OUTBOUND
            if (provenance := record.delivery_provenance) is not None
        }
        if not idempotency_keys:
            return {}
        documents = self._find(
            _RUNS,
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": snapshot.conversation_id,
                    "context.subject_id": subject_id,
                    "command.action": "store_reply",
                    "command.idempotency_key": {"$in": sorted(idempotency_keys)},
                },
            ),
            sort=[("run_id", 1)],
            limit=len(idempotency_keys) + 1,
        )
        if len(documents) > len(idempotency_keys):
            raise ConversationModelInputError(
                "stored delivery proof is not unique"
            )

        proofs: dict[str, RunRecord] = {}
        for document in documents:
            run = self._decode_run(document)
            command = run.command
            if (
                run.tenant_id != self._tenant_id
                or run.conversation_id != snapshot.conversation_id
                or run.context.subject_id != subject_id
                or command is None
                or command.action.value != "store_reply"
                or command.idempotency_key not in idempotency_keys
            ):
                raise ConversationModelInputError(
                    "stored delivery proof crossed its bounded query"
                )
            if command.idempotency_key in proofs:
                raise ConversationModelInputError(
                    "stored delivery proof is not unique"
                )
            proofs[command.idempotency_key] = run
        return proofs

    def _find(
        self,
        collection_name: str,
        query: dict[str, object],
        *,
        sort: list[tuple[str, int]],
        limit: int,
    ) -> list[dict[str, object]]:
        try:
            values = list(
                self._database[collection_name].find(
                    query,
                    sort=sort,
                    limit=limit,
                    max_time_ms=self._max_time_ms,
                )
            )
        except Exception as exc:
            raise ConversationModelInputError(
                "conversation model-input storage is unavailable"
            ) from exc
        if len(values) > limit or any(not isinstance(value, dict) for value in values):
            raise ConversationModelInputError(
                "conversation model-input storage returned an invalid result"
            )
        return cast(list[dict[str, object]], values)

    @staticmethod
    def _decode(document: Mapping[str, object]) -> BusinessMessageRecord:
        try:
            return message_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise ConversationModelInputError(
                "stored conversation message is invalid"
            ) from exc

    @staticmethod
    def _decode_run(document: Mapping[str, object]) -> RunRecord:
        try:
            return run_record_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise ConversationModelInputError(
                "stored delivery proof is invalid"
            ) from exc

    def _validate_current_turn(
        self,
        *,
        records: tuple[BusinessMessageRecord, ...],
        snapshot: TurnSnapshot,
        subject_id: str,
        first_sequence: int,
    ) -> tuple[ConversationTurnMessage, ...]:
        ordered = tuple(sorted(records, key=lambda record: record.sequence))
        if len(ordered) != len(snapshot.message_ids):
            raise ConversationModelInputError(
                "stored current turn does not match the sealed snapshot"
            )
        self._assert_scoped_records(
            records=ordered,
            snapshot=snapshot,
            subject_id=subject_id,
        )
        if any(record.direction != MessageDirection.INBOUND for record in ordered):
            raise ConversationModelInputError("current turn contains a non-user message")
        expected_sequences = tuple(range(first_sequence, snapshot.high_watermark + 1))
        if tuple(record.sequence for record in ordered) != expected_sequences:
            raise ConversationModelInputError(
                "stored current turn is not the snapshot sequence window"
            )
        if ordered[-1].sequence != snapshot.high_watermark:
            raise ConversationModelInputError(
                "stored current turn does not reach the snapshot high watermark"
            )
        if tuple(record.message_id for record in ordered) != snapshot.message_ids:
            raise ConversationModelInputError(
                "stored current turn message ids do not match the snapshot"
            )
        if "\n".join(record.text for record in ordered) != snapshot.text:
            raise ConversationModelInputError(
                "stored current turn text does not match the snapshot"
            )
        return tuple(
            ConversationTurnMessage(message_id=record.message_id, text=record.text)
            for record in ordered
        )

    def _bounded_history(
        self,
        *,
        records: tuple[BusinessMessageRecord, ...],
        snapshot: TurnSnapshot,
        subject_id: str,
        before_sequence: int,
        delivery_proofs: Mapping[str, RunRecord],
    ) -> tuple[ConversationHistoryMessage, ...]:
        newest_first = tuple(
            sorted(records, key=lambda record: record.sequence, reverse=True)
        )

        selected_newest_first: list[ConversationHistoryMessage] = []
        character_count = 0
        for record in newest_first:
            if len(selected_newest_first) == _MAX_HISTORY_MESSAGES:
                break
            history_message = _history_message(
                record,
                delivery_proofs=delivery_proofs,
                visible_by_sequence=snapshot.high_watermark,
                tenant_id=self._tenant_id,
            )
            if history_message is None:
                continue
            if character_count + len(history_message.text) > _MAX_HISTORY_CHARACTERS:
                break
            selected_newest_first.append(history_message)
            character_count += len(history_message.text)
        selected_newest_first.reverse()
        return tuple(selected_newest_first)

    def _validate_history_candidates(
        self,
        *,
        records: tuple[BusinessMessageRecord, ...],
        snapshot: TurnSnapshot,
        subject_id: str,
        before_sequence: int,
    ) -> None:
        self._assert_scoped_records(
            records=records,
            snapshot=snapshot,
            subject_id=subject_id,
        )
        if len({record.sequence for record in records}) != len(records):
            raise ConversationModelInputError(
                "conversation history repeats a message sequence"
            )
        if any(record.sequence >= before_sequence for record in records):
            raise ConversationModelInputError(
                "conversation history overlaps the current turn"
            )

    def _assert_scoped_records(
        self,
        *,
        records: tuple[BusinessMessageRecord, ...],
        snapshot: TurnSnapshot,
        subject_id: str,
    ) -> None:
        for record in records:
            if record.tenant_id != self._tenant_id:
                raise ConversationModelInputError(
                    "stored conversation message crossed the repository tenant"
                )
            if record.conversation_id != snapshot.conversation_id:
                raise ConversationModelInputError(
                    "stored message crossed conversation scope"
                )
            if record.user_id != subject_id:
                raise ConversationModelInputError("stored message crossed user scope")


def _history_message(
    record: BusinessMessageRecord,
    *,
    delivery_proofs: Mapping[str, RunRecord],
    visible_by_sequence: int,
    tenant_id: str,
) -> ConversationHistoryMessage | None:
    if record.direction == MessageDirection.INBOUND:
        return ConversationHistoryMessage(
            role=ConversationMessageRole.USER,
            text=record.text,
        )
    provenance = record.delivery_provenance
    proof = None if provenance is None else delivery_proofs.get(provenance.idempotency_key)
    if (
        record.direction == MessageDirection.OUTBOUND
        and proof is not None
        and matches_completed_store_reply(
            run=proof,
            message=record,
            tenant_id=tenant_id,
            visible_by_sequence=visible_by_sequence,
        )
    ):
        return ConversationHistoryMessage(
            role=ConversationMessageRole.ASSISTANT,
            text=record.text,
        )
    return None
