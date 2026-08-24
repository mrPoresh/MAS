from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import Enum

from intent_platform.domain.assembly import ClarificationEpisodeState
from intent_platform.domain.enums import (
    ClarificationEpisodeStatus,
    ClarificationQuestionType,
)
from intent_platform.storage.business_models import (
    BonusRecord,
    BusinessMessageRecord,
    ConversationRecord,
    DeliveryProvenance,
    DocumentRecord,
    DocumentStatusCategory,
    MessageDirection,
    PayoutRecord,
    PayoutStatusCategory,
    PromotionPresentation,
    PromotionRecord,
    SafeStatusReason,
)

_MISSING = object()

type BusinessRecord = (
    BonusRecord
    | PromotionRecord
    | PayoutRecord
    | DocumentRecord
    | ConversationRecord
    | BusinessMessageRecord
)


class LegacyClarificationMigrationRequired(ValueError):
    """A non-empty scalar episode cannot be reconstructed without guessing."""


def business_document_payload(record: BusinessRecord) -> dict[str, object]:
    """Encode one strict business record into provider-neutral document values."""

    supported = (
        BonusRecord,
        PromotionRecord,
        PayoutRecord,
        DocumentRecord,
        ConversationRecord,
        BusinessMessageRecord,
    )
    if not isinstance(record, supported):
        raise TypeError("unsupported business record type")
    payload = _document_value(record.model_dump(mode="python"))
    if not isinstance(payload, dict):
        raise TypeError("business record must encode to a document")
    return payload


def bonus_from_document(payload: Mapping[str, object]) -> BonusRecord:
    values = _document_without_mongo_id(payload)
    values["required_roles"] = _tuple_field(
        values.get("required_roles"),
        field_name="required_roles",
    )
    return BonusRecord.model_validate(values)


def promotion_from_document(payload: Mapping[str, object]) -> PromotionRecord:
    values = _document_without_mongo_id(payload)
    values["eligible_countries"] = _tuple_field(
        values.get("eligible_countries"),
        field_name="eligible_countries",
    )
    presentations = _tuple_field(
        values.get("presentations"),
        field_name="presentations",
    )
    values["presentations"] = tuple(
        _presentation_from_value(item) for item in presentations
    )
    return PromotionRecord.model_validate(values)


def payout_from_document(payload: Mapping[str, object]) -> PayoutRecord:
    values = _document_without_mongo_id(payload)
    values["normalized_category"] = _enum_field(
        values.get("normalized_category"),
        enum_type=PayoutStatusCategory,
        field_name="normalized_category",
    )
    values["safe_reason"] = _safe_reason_from_value(values.get("safe_reason"))
    return PayoutRecord.model_validate(values)


def document_from_document(payload: Mapping[str, object]) -> DocumentRecord:
    values = _document_without_mongo_id(payload)
    values["normalized_category"] = _enum_field(
        values.get("normalized_category"),
        enum_type=DocumentStatusCategory,
        field_name="normalized_category",
    )
    values["safe_reason"] = _safe_reason_from_value(values.get("safe_reason"))
    return DocumentRecord.model_validate(values)


def conversation_from_document(payload: Mapping[str, object]) -> ConversationRecord:
    values = _document_without_mongo_id(payload)
    legacy_attempts = values.pop("clarification_attempts", _MISSING)
    nested = values.get("clarification_episode", _MISSING)
    if nested is _MISSING:
        if legacy_attempts is not _MISSING:
            if not isinstance(legacy_attempts, int) or isinstance(legacy_attempts, bool):
                raise TypeError("stored clarification_attempts must be an integer")
            if legacy_attempts != 0:
                raise LegacyClarificationMigrationRequired(
                    "nonzero legacy clarification state requires migration"
                )
        values["clarification_episode"] = ClarificationEpisodeState()
    elif legacy_attempts is not _MISSING:
        raise ValueError("conversation has two clarification state authorities")
    else:
        values["clarification_episode"] = _clarification_episode_from_value(nested)
    return ConversationRecord.model_validate(values)


def message_from_document(payload: Mapping[str, object]) -> BusinessMessageRecord:
    values = _document_without_mongo_id(payload)
    values["direction"] = _enum_field(
        values.get("direction"),
        enum_type=MessageDirection,
        field_name="direction",
    )
    provenance = values.get("delivery_provenance")
    if provenance is not None:
        values["delivery_provenance"] = _delivery_provenance_from_value(provenance)
    return BusinessMessageRecord.model_validate(values)


def _document_without_mongo_id(payload: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(payload, Mapping):
        raise TypeError("stored business document must be a mapping")
    if any(not isinstance(key, str) for key in payload):
        raise TypeError("stored business document keys must be strings")
    values = dict(payload)
    values.pop("_id", None)
    return values


def _tuple_field(value: object, *, field_name: str) -> tuple[object, ...]:
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    raise TypeError(f"stored {field_name} must be an array")


def _presentation_from_value(value: object) -> PromotionPresentation:
    if isinstance(value, PromotionPresentation):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored promotion presentation must be a document")
    return PromotionPresentation.model_validate(dict(value))


def _safe_reason_from_value(value: object) -> SafeStatusReason | None:
    if value is None or isinstance(value, SafeStatusReason):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored safe reason must be a document or null")
    return SafeStatusReason.model_validate(dict(value))


def _delivery_provenance_from_value(value: object) -> DeliveryProvenance:
    if isinstance(value, DeliveryProvenance):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored delivery_provenance must be a document")
    if any(not isinstance(key, str) for key in value):
        raise TypeError("stored delivery_provenance keys must be strings")
    return DeliveryProvenance.model_validate(dict(value))


def _clarification_episode_from_value(value: object) -> ClarificationEpisodeState:
    if isinstance(value, ClarificationEpisodeState):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored clarification_episode must be a document")
    if any(not isinstance(key, str) for key in value):
        raise TypeError("stored clarification_episode keys must be strings")
    values = dict(value)
    if "status" in values:
        values["status"] = _enum_field(
            values["status"],
            enum_type=ClarificationEpisodeStatus,
            field_name="clarification_episode.status",
        )
    question_type = values.get("last_question_type")
    if question_type is not None:
        values["last_question_type"] = _enum_field(
            question_type,
            enum_type=ClarificationQuestionType,
            field_name="clarification_episode.last_question_type",
        )
    started_at = values.get("started_at")
    if started_at is not None and not isinstance(started_at, datetime):
        raise TypeError("stored clarification_episode.started_at must be a datetime")
    return ClarificationEpisodeState.model_validate(values)


def _enum_field[
    TEnum: Enum,
](
    value: object,
    *,
    enum_type: type[TEnum],
    field_name: str,
) -> TEnum:
    if isinstance(value, enum_type):
        return value
    if not isinstance(value, str):
        raise TypeError(f"stored {field_name} must be a string")
    return enum_type(value)


def _document_value(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        document: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("business document keys must be strings")
            document[key] = _document_value(item)
        return document
    if isinstance(value, (tuple, list)):
        return [_document_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool, datetime)):
        return value
    raise TypeError(f"unsupported business document value: {type(value).__name__}")
