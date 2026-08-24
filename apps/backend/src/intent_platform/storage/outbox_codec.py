from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import Enum

from intent_platform.application.outbox import OutboxEntryStatus
from intent_platform.domain.decisions import (
    ActionArguments,
    RevisionFence,
    expected_arguments_type,
)
from intent_platform.domain.enums import ActionName, ReceiptStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.observability.context import decode_optional_trace_context
from intent_platform.storage.outbox_models import (
    ActionOutboxEntry,
    ExecutionReceiptRecord,
)


def outbox_document_payload(entry: ActionOutboxEntry) -> dict[str, object]:
    if not isinstance(entry, ActionOutboxEntry):
        raise TypeError("outbox codec requires a strict ActionOutboxEntry")
    values = entry.model_dump(mode="python")
    if entry.trace_context is not None:
        values["trace_context"] = entry.trace_context.model_dump(mode="python")
    payload = _document_value(values)
    if not isinstance(payload, dict):
        raise TypeError("outbox entry must encode to a document")
    return payload


def receipt_document_payload(record: ExecutionReceiptRecord) -> dict[str, object]:
    if not isinstance(record, ExecutionReceiptRecord):
        raise TypeError("receipt codec requires a strict ExecutionReceiptRecord")
    values = record.model_dump(mode="python")
    if record.trace_context is not None:
        values["trace_context"] = record.trace_context.model_dump(mode="python")
    payload = _document_value(values)
    if not isinstance(payload, dict):
        raise TypeError("execution receipt must encode to a document")
    return payload


def outbox_entry_from_document(payload: Mapping[str, object]) -> ActionOutboxEntry:
    values = _document_without_mongo_id(payload)
    _decode_trace(values)
    values["status"] = _enum_field(
        values.get("status"),
        enum_type=OutboxEntryStatus,
        field_name="status",
    )
    values["command"] = _command_from_value(values.get("command"))
    return ActionOutboxEntry.model_validate(values)


def receipt_record_from_document(payload: Mapping[str, object]) -> ExecutionReceiptRecord:
    values = _document_without_mongo_id(payload)
    _decode_trace(values)
    values["receipt"] = _receipt_from_value(values.get("receipt"))
    return ExecutionReceiptRecord.model_validate(values)


def _decode_trace(values: dict[str, object]) -> None:
    decoded = decode_optional_trace_context(values.get("trace_context"))
    if decoded is None:
        values.pop("trace_context", None)
    else:
        values["trace_context"] = decoded


def _receipt_from_value(value: object) -> ExecutionReceipt:
    if isinstance(value, ExecutionReceipt):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored execution receipt must be a document")
    values = _string_keyed_document(value, description="execution receipt")
    values["status"] = _enum_field(
        values.get("status"),
        enum_type=ReceiptStatus,
        field_name="receipt.status",
    )
    return ExecutionReceipt.model_validate(values)


def _command_from_value(value: object) -> ActionCommand:
    if isinstance(value, ActionCommand):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored action command must be a document")
    values = _string_keyed_document(value, description="action command")
    action = _enum_field(
        values.get("action"),
        enum_type=ActionName,
        field_name="command.action",
    )
    values["action"] = action
    values["arguments"] = _arguments_from_value(values.get("arguments"), action=action)
    values["revision_fence"] = _fence_from_value(values.get("revision_fence"))
    return ActionCommand.model_validate(values)


def _arguments_from_value(value: object, *, action: ActionName) -> ActionArguments:
    expected = expected_arguments_type(action)
    if isinstance(value, expected):
        return value  # type: ignore[return-value]
    if not isinstance(value, Mapping):
        raise TypeError("stored action arguments must be a document")
    arguments = expected.model_validate(
        _string_keyed_document(value, description="action arguments")
    )
    if not isinstance(arguments, ActionArguments):
        raise TypeError("stored action arguments do not match their action")
    return arguments


def _fence_from_value(value: object) -> RevisionFence:
    if isinstance(value, RevisionFence):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored revision fence must be a document")
    return RevisionFence.model_validate(
        _string_keyed_document(value, description="revision fence")
    )


def _document_without_mongo_id(payload: Mapping[str, object]) -> dict[str, object]:
    values = _string_keyed_document(payload, description="outbox document")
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


def _document_value(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        document: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("outbox document keys must be strings")
            document[key] = _document_value(item)
        return document
    if isinstance(value, (tuple, list)):
        return [_document_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool, datetime)):
        return value
    raise TypeError(f"unsupported outbox document value: {type(value).__name__}")
