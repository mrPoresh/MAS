from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import Enum

from intent_platform.application.reply_delivery import PreparedDeliveryRun
from intent_platform.application.run_audit import RunAudit
from intent_platform.domain.assembly import ActionCommitBoundary, ActiveRunFence
from intent_platform.domain.context import (
    ActionBindingLock,
    DependencyLock,
    RunContext,
    TurnSnapshot,
)
from intent_platform.domain.decisions import (
    ActionArguments,
    RevisionFence,
    expected_arguments_type,
)
from intent_platform.domain.delivery import ReplyPlan
from intent_platform.domain.enums import ActionName, RunStatus, TurnCloseReason
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.observability.context import decode_optional_trace_context
from intent_platform.storage.run_models import RunRecord, SealedTurnRecord


def run_document_payload(record: RunRecord) -> dict[str, object]:
    if not isinstance(record, RunRecord):
        raise TypeError("run codec requires a strict RunRecord")
    if record.schema_version != "2.0":
        raise TypeError("legacy run records are read-only inspection artifacts")
    values = record.model_dump(mode="python")
    if record.trace_context is not None:
        values["trace_context"] = record.trace_context.model_dump(mode="python")
    if record.prepared_delivery is not None:
        values["prepared_delivery"] = record.prepared_delivery.model_dump_json()
    if record.receipt is not None:
        values["receipt"] = record.receipt.model_dump_json()
    payload = _document_value(values)
    if not isinstance(payload, dict):
        raise TypeError("run record must encode to a document")
    return payload


_SNAPSHOT_FIELDS = frozenset(
    {
        "tenant_id",
        "conversation_id",
        "turn_id",
        "conversation_revision",
        "high_watermark",
        "message_ids",
        "text",
        "closed_at",
        "close_reason",
    }
)
_DISPATCH_FIELDS = frozenset(
    {
        "run_id",
        "attempt_count",
        "available_at",
        "lease_owner",
        "lease_until",
        "dead_lettered_at",
        "last_reason_code",
        "trace_context",
    }
)


def sealed_turn_from_document(payload: Mapping[str, object]) -> SealedTurnRecord:
    """Decode a sealed turn whose dispatch fields may not exist yet.

    The snapshot is stored inline by the assembly worker, so the envelope is
    reassembled around it rather than expecting a nested document.
    """

    values = _document_without_mongo_id(payload)
    snapshot = _snapshot_from_value(values)
    envelope: dict[str, object] = {
        "tenant_id": snapshot.tenant_id,
        "conversation_id": snapshot.conversation_id,
        "turn_id": snapshot.turn_id,
        "snapshot": snapshot,
    }
    if "schema_version" in values:
        envelope["schema_version"] = values["schema_version"]
    for field in _DISPATCH_FIELDS:
        if values.get(field) is not None:
            envelope[field] = values[field]
    _decode_trace(envelope)
    return SealedTurnRecord.model_validate(envelope)


def run_record_from_document(payload: Mapping[str, object]) -> RunRecord:
    values = _document_without_mongo_id(payload)
    _decode_trace(values)
    if values.get("schema_version") not in {"1.0", "2.0"}:
        raise ValueError("stored run schema version is unsupported")
    values["context"] = _context_from_value(values.get("context"))
    values["fence"] = _fence_from_value(values.get("fence"))
    command = values.get("command")
    if command is not None:
        values["command"] = _command_from_value(command)
    reply_plan = values.get("reply_plan")
    if reply_plan is not None:
        values["reply_plan"] = _reply_plan_from_value(reply_plan)
    prepared_delivery = values.get("prepared_delivery")
    if prepared_delivery is not None:
        values["prepared_delivery"] = _prepared_delivery_from_value(prepared_delivery)
    receipt = values.get("receipt")
    if receipt is not None:
        values["receipt"] = _receipt_from_value(receipt)
    audit = values.get("audit")
    if audit is not None:
        values["audit"] = _audit_from_value(audit)
    return RunRecord.model_validate(values)


def _decode_trace(values: dict[str, object]) -> None:
    decoded = decode_optional_trace_context(values.get("trace_context"))
    if decoded is None:
        values.pop("trace_context", None)
    else:
        values["trace_context"] = decoded


def _command_from_value(value: object) -> ActionCommand:
    if isinstance(value, ActionCommand):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored run command must be a document")
    values = _string_keyed_document(value, description="run command")
    action = _enum_field(
        values.get("action"),
        enum_type=ActionName,
        field_name="command.action",
    )
    values["action"] = action
    values["arguments"] = _arguments_from_value(values.get("arguments"), action=action)
    values["revision_fence"] = _revision_fence_from_value(values.get("revision_fence"))
    return ActionCommand.model_validate(values)


def _arguments_from_value(value: object, *, action: ActionName) -> ActionArguments:
    expected = expected_arguments_type(action)
    if isinstance(value, expected):
        return value  # type: ignore[return-value]
    if not isinstance(value, Mapping):
        raise TypeError("stored run command arguments must be a document")
    arguments = expected.model_validate(
        _string_keyed_document(value, description="run command arguments")
    )
    if not isinstance(arguments, ActionArguments):
        raise TypeError("stored run command arguments do not match their action")
    return arguments


def _revision_fence_from_value(value: object) -> RevisionFence:
    if isinstance(value, RevisionFence):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored command revision fence must be a document")
    return RevisionFence.model_validate(
        _string_keyed_document(value, description="command revision fence")
    )


def _reply_plan_from_value(value: object) -> ReplyPlan:
    if isinstance(value, ReplyPlan):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored reply plan must be a document")
    return ReplyPlan.model_validate(_string_keyed_document(value, description="reply plan"))


def _prepared_delivery_from_value(value: object) -> PreparedDeliveryRun:
    if isinstance(value, PreparedDeliveryRun):
        return value
    if not isinstance(value, str):
        raise TypeError("stored prepared delivery must be strict contract JSON")
    return PreparedDeliveryRun.model_validate_json(value, strict=True)


def _receipt_from_value(value: object) -> ExecutionReceipt:
    if isinstance(value, ExecutionReceipt):
        return value
    if not isinstance(value, str):
        raise TypeError("stored run receipt must be strict contract JSON")
    return ExecutionReceipt.model_validate_json(value, strict=True)


def _audit_from_value(value: object) -> RunAudit:
    """Rebuild the audit, coercing the enum names BSON stored as plain strings.

    Strictness is relaxed only for this projection. It carries no authority: it
    is display data, and every length, range, and cross-field validator on
    RunAudit still applies. Hand-decoding a dozen nested enums would add no
    safety here, only places to get one wrong.
    """

    if isinstance(value, RunAudit):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored run audit must be a document")
    return RunAudit.model_validate(
        _string_keyed_document(value, description="run audit"),
        strict=False,
    )


def _snapshot_from_value(values: dict[str, object]) -> TurnSnapshot:
    """The snapshot lives inline in turn_snapshots, not under a nested key."""

    nested = values.get("snapshot")
    if isinstance(nested, TurnSnapshot):
        return nested
    source: Mapping[str, object] = nested if isinstance(nested, Mapping) else values
    document = _string_keyed_document(source, description="turn snapshot")
    document["message_ids"] = _tuple_field(
        document.get("message_ids"),
        field_name="message_ids",
    )
    document["close_reason"] = _enum_field(
        document.get("close_reason"),
        enum_type=TurnCloseReason,
        field_name="close_reason",
    )
    return TurnSnapshot.model_validate(
        {key: value for key, value in document.items() if key in _SNAPSHOT_FIELDS}
    )


def _context_from_value(value: object) -> RunContext:
    if isinstance(value, RunContext):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored run context must be a document")
    values = _string_keyed_document(value, description="run context")
    values["dependency_lock"] = _lock_from_value(values.get("dependency_lock"))
    limits = values.get("limits")
    if limits is not None:
        values["limits"] = ExecutionLimits.model_validate(
            _string_keyed_document(limits, description="run limits")
            if isinstance(limits, Mapping)
            else limits
        )
    return RunContext.model_validate(values)


def _lock_from_value(value: object) -> DependencyLock:
    if isinstance(value, DependencyLock):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored dependency lock must be a document")
    values = _string_keyed_document(value, description="dependency lock")
    for field in ("policies", "tools", "verifiers", "authenticators", "actions", "approval_roles"):
        if field in values:
            values[field] = _tuple_field(values.get(field), field_name=field)
    bindings = values.get("action_bindings")
    if bindings is not None:
        values["action_bindings"] = tuple(
            _binding_from_value(item)
            for item in _tuple_field(bindings, field_name="action_bindings")
        )
    return DependencyLock.model_validate(values)


def _binding_from_value(value: object) -> ActionBindingLock:
    if isinstance(value, ActionBindingLock):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored action binding must be a document")
    values = _string_keyed_document(value, description="action binding")
    values["action"] = _enum_field(
        values.get("action"),
        enum_type=ActionName,
        field_name="action_binding.action",
    )
    return ActionBindingLock.model_validate(values)


def _fence_from_value(value: object) -> ActiveRunFence:
    if isinstance(value, ActiveRunFence):
        return value
    if not isinstance(value, Mapping):
        raise TypeError("stored run fence must be a document")
    values = _string_keyed_document(value, description="run fence")
    values["status"] = _enum_field(
        values.get("status"),
        enum_type=RunStatus,
        field_name="fence.status",
    )
    commit = values.get("action_commit")
    if commit is not None:
        values["action_commit"] = ActionCommitBoundary.model_validate(
            _string_keyed_document(commit, description="action commit")
            if isinstance(commit, Mapping)
            else commit
        )
    return ActiveRunFence.model_validate(values)


def _document_without_mongo_id(payload: Mapping[str, object]) -> dict[str, object]:
    values = _string_keyed_document(payload, description="run document")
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


def _tuple_field(value: object, *, field_name: str) -> tuple[object, ...]:
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    raise TypeError(f"stored {field_name} must be an array")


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
                raise TypeError("run document keys must be strings")
            document[key] = _document_value(item)
        return document
    if isinstance(value, (tuple, list)):
        return [_document_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool, datetime)):
        return value
    raise TypeError(f"unsupported run document value: {type(value).__name__}")
