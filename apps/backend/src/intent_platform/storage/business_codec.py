from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import Enum

from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    DocumentStatusCategory,
    MessageDirection,
    PayoutRecord,
    PayoutStatusCategory,
    PromotionPresentation,
    PromotionRecord,
    SafeStatusReason,
)

type BusinessRecord = (
    PromotionRecord
    | PayoutRecord
    | DocumentRecord
    | ConversationRecord
    | BusinessMessageRecord
)


def business_document_payload(record: BusinessRecord) -> dict[str, object]:
    """Encode one strict business record into provider-neutral document values."""

    supported = (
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
    return ConversationRecord.model_validate(_document_without_mongo_id(payload))


def message_from_document(payload: Mapping[str, object]) -> BusinessMessageRecord:
    values = _document_without_mongo_id(payload)
    values["direction"] = _enum_field(
        values.get("direction"),
        enum_type=MessageDirection,
        field_name="direction",
    )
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
