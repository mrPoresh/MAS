from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import Enum

from intent_platform.application.run_audit import RunAudit
from intent_platform.domain.assembly import ActionCommitBoundary, ActiveRunFence
from intent_platform.domain.context import (
    ActionBindingLock,
    DependencyLock,
    RunContext,
    TurnSnapshot,
)
from intent_platform.domain.enums import ActionName, RunStatus, TurnCloseReason
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.storage.run_models import RunRecord, SealedTurnRecord


def run_document_payload(record: RunRecord) -> dict[str, object]:
    if not isinstance(record, RunRecord):
        raise TypeError("run codec requires a strict RunRecord")
    payload = _document_value(record.model_dump(mode="python"))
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
    return SealedTurnRecord.model_validate(envelope)


def run_record_from_document(payload: Mapping[str, object]) -> RunRecord:
    values = _document_without_mongo_id(payload)
    values["context"] = _context_from_value(values.get("context"))
    values["fence"] = _fence_from_value(values.get("fence"))
    audit = values.get("audit")
    if audit is not None:
        values["audit"] = _audit_from_value(audit)
    return RunRecord.model_validate(values)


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
