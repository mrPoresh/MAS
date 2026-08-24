from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import Enum

from intent_platform.domain.assembly import TurnCandidate
from intent_platform.domain.context import MessageRecord, TurnSnapshot
from intent_platform.domain.enums import TurnAssemblyStatus, TurnCloseReason
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.observability.context import TraceContext, decode_optional_trace_context
from intent_platform.storage.ingress_models import (
    AssemblyEventStatus,
    AssemblyEventType,
    AssemblySchedulingEvent,
    ConversationBindingRecord,
    IdentityPinKind,
    IngressReceiptRecord,
    TrustedIdentityPin,
    TurnCandidateRecord,
)

type IngressRecord = (
    ConversationBindingRecord
    | IngressReceiptRecord
    | AssemblySchedulingEvent
    | TurnCandidateRecord
)


def ingress_document_payload(record: IngressRecord) -> dict[str, object]:
    supported = (
        ConversationBindingRecord,
        IngressReceiptRecord,
        AssemblySchedulingEvent,
        TurnCandidateRecord,
    )
    if not isinstance(record, supported):
        raise TypeError("unsupported ingress record type")
    values = record.model_dump(mode="python")
    trace = getattr(record, "trace_context", None)
    if isinstance(trace, TraceContext):
        values["trace_context"] = trace.model_dump(mode="python")
    payload = _document_value(values)
    if not isinstance(payload, dict):
        raise TypeError("ingress record must encode to a document")
    return payload


def binding_from_document(payload: Mapping[str, object]) -> ConversationBindingRecord:
    values = _document_without_mongo_id(payload)
    values["identity"] = _identity_from_value(values.get("identity"))
    return ConversationBindingRecord.model_validate(values)


def receipt_from_document(payload: Mapping[str, object]) -> IngressReceiptRecord:
    values = _document_without_mongo_id(payload)
    values["identity"] = _identity_from_value(values.get("identity"))
    _decode_trace(values)
    return IngressReceiptRecord.model_validate(values)


def assembly_event_from_document(payload: Mapping[str, object]) -> AssemblySchedulingEvent:
    values = _document_without_mongo_id(payload)
    _decode_trace(values)
    values["event_type"] = _enum_field(
        values.get("event_type"),
        enum_type=AssemblyEventType,
        field_name="event_type",
    )
    values["status"] = _enum_field(
        values.get("status"),
        enum_type=AssemblyEventStatus,
        field_name="status",
    )
    return AssemblySchedulingEvent.model_validate(values)


def turn_snapshot_document_payload(snapshot: TurnSnapshot) -> dict[str, object]:
    if not isinstance(snapshot, TurnSnapshot):
        raise TypeError("turn snapshot codec requires a strict TurnSnapshot")
    payload = _document_value(snapshot.model_dump(mode="python"))
    if not isinstance(payload, dict):
        raise TypeError("turn snapshot must encode to a document")
    return payload


def turn_snapshot_from_document(payload: Mapping[str, object]) -> TurnSnapshot:
    values = _document_without_mongo_id(payload)
    values["message_ids"] = _tuple_field(
        values.get("message_ids"),
        field_name="message_ids",
    )
    values["close_reason"] = _enum_field(
        values.get("close_reason"),
        enum_type=TurnCloseReason,
        field_name="close_reason",
    )
    return TurnSnapshot.model_validate(values)


def candidate_record_from_document(payload: Mapping[str, object]) -> TurnCandidateRecord:
    values = _document_without_mongo_id(payload)
    values["candidate"] = _candidate_from_value(values.get("candidate"))
    _decode_trace(values)
    return TurnCandidateRecord.model_validate(values)


def _decode_trace(values: dict[str, object]) -> None:
    decoded = decode_optional_trace_context(values.get("trace_context"))
    if decoded is None:
        values.pop("trace_context", None)
    else:
        values["trace_context"] = decoded


def _candidate_from_value(value: object) -> TurnCandidate:
    if isinstance(value, TurnCandidate):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored turn candidate must be a document")
    values = _string_keyed_document(value, description="turn candidate")
    values["status"] = _enum_field(
        values.get("status"),
        enum_type=TurnAssemblyStatus,
        field_name="candidate.status",
    )
    close_reason = values.get("close_reason")
    if close_reason is not None:
        values["close_reason"] = _enum_field(
            close_reason,
            enum_type=TurnCloseReason,
            field_name="candidate.close_reason",
        )
    limits = values.get("limits")
    if not isinstance(limits, Mapping):
        raise TypeError("stored candidate limits must be a document")
    values["limits"] = ExecutionLimits.model_validate(
        _string_keyed_document(limits, description="candidate limits")
    )
    messages = _tuple_field(values.get("messages"), field_name="candidate.messages")
    values["messages"] = tuple(_message_from_value(item) for item in messages)
    return TurnCandidate.model_validate(values)


def _message_from_value(value: object) -> MessageRecord:
    if isinstance(value, MessageRecord):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored candidate message must be a document")
    return MessageRecord.model_validate(
        _string_keyed_document(value, description="candidate message")
    )


def _identity_from_value(value: object) -> TrustedIdentityPin:
    if isinstance(value, TrustedIdentityPin):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored identity pin must be a document")
    values = _string_keyed_document(value, description="identity pin")
    values["kind"] = _enum_field(
        values.get("kind"),
        enum_type=IdentityPinKind,
        field_name="identity.kind",
    )
    return TrustedIdentityPin.model_validate(values)


def _document_without_mongo_id(payload: Mapping[str, object]) -> dict[str, object]:
    values = _string_keyed_document(payload, description="ingress document")
    values.pop("_id", None)
    return values


def _string_keyed_document(
    payload: Mapping[str, object],
    *,
    description: str,
) -> dict[str, object]:
    if any(not isinstance(key, str) for key in payload):
        raise TypeError(f"stored {description} keys must be strings")
    return {str(key): value for key, value in payload.items()}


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


def _tuple_field(value: object, *, field_name: str) -> tuple[object, ...]:
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    raise TypeError(f"stored {field_name} must be an array")


def _document_value(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        document: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("ingress document keys must be strings")
            document[key] = _document_value(item)
        return document
    if isinstance(value, (tuple, list)):
        return [_document_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool, datetime)):
        return value
    raise TypeError(f"unsupported ingress document value: {type(value).__name__}")
