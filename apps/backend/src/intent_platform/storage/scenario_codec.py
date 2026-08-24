from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from intent_platform.application.scenario_versions import (
    ScenarioAssignment,
    ScenarioLifecycleLedgerRecord,
    ScenarioRuntimeLane,
    ScenarioStoreContractError,
    ScenarioVersionProvenance,
    ScenarioVersionRecord,
)
from intent_platform.domain.base import VersionedRef
from intent_platform.domain.scenario_lifecycle import (
    ScenarioLifecycleExecution,
    ScenarioLifecycleReceipt,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

_VERSION_FIELDS = frozenset(
    {
        "_id",
        "schema_version",
        "tenant_id",
        "lane",
        "provenance",
        "scenario_key",
        "scenario_ref",
        "definition",
        "definition_fingerprint",
        "lifecycle_status",
        "publication_status",
        "state_revision",
        "created_at",
        "updated_at",
    }
)
_ASSIGNMENT_FIELDS = frozenset(
    {
        "_id",
        "schema_version",
        "tenant_id",
        "assignment_key",
        "scenario_ref",
        "scenario_state_revision",
        "assignment_revision",
        "created_at",
        "updated_at",
    }
)
_LIFECYCLE_FIELDS = frozenset(
    {
        "_id",
        "schema_version",
        "tenant_id",
        "lane",
        "idempotency_key",
        "command_id",
        "operation",
        "scenario_key",
        "execution_fingerprint",
        "stable_execution_fingerprint",
        "execution",
        "receipt",
        "completed_at",
    }
)


def scenario_ref_key(scenario_ref: VersionedRef) -> str:
    if not isinstance(scenario_ref, VersionedRef) or scenario_ref.kind != "scenario":
        raise ScenarioStoreContractError("scenario storage key requires a scenario ref")
    return "\x1f".join(
        (
            scenario_ref.kind,
            scenario_ref.definition_id,
            scenario_ref.version,
            scenario_ref.fingerprint,
        )
    )


def scenario_version_document(record: ScenarioVersionRecord) -> dict[str, object]:
    if not isinstance(record, ScenarioVersionRecord):
        raise ScenarioStoreContractError(
            "scenario version codec requires a strict ScenarioVersionRecord"
        )
    scenario_key = scenario_ref_key(record.scenario_ref)
    return {
        "_id": {
            "tenant_id": record.tenant_id,
            "lane": record.lane.value,
            "scenario_key": scenario_key,
        },
        "schema_version": record.schema_version,
        "tenant_id": record.tenant_id,
        "lane": record.lane.value,
        "provenance": record.provenance.value,
        "scenario_key": scenario_key,
        "scenario_ref": record.scenario_ref.model_dump(mode="json"),
        "definition": record.definition.model_dump(mode="json"),
        "definition_fingerprint": record.definition_fingerprint,
        "lifecycle_status": record.lifecycle_status.value,
        "publication_status": record.publication_status.value,
        "state_revision": record.state_revision,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def scenario_version_from_document(document: Mapping[str, Any]) -> ScenarioVersionRecord:
    _require_exact_fields(document, _VERSION_FIELDS, name="scenario version")
    try:
        definition = ScenarioDefinition.model_validate_json(
            json.dumps(document["definition"], ensure_ascii=False)
        )
        ref = VersionedRef.model_validate_json(
            json.dumps(document["scenario_ref"], ensure_ascii=False)
        )
        if definition.scenario_ref != ref:
            raise ValueError("scenario ref differs from its immutable definition")
        if document["scenario_key"] != scenario_ref_key(ref):
            raise ValueError("scenario key differs from its ref")
        record = ScenarioVersionRecord(
            schema_version=document["schema_version"],
            tenant_id=document["tenant_id"],
            lane=ScenarioRuntimeLane(document["lane"]),
            provenance=ScenarioVersionProvenance(document["provenance"]),
            definition=definition,
            definition_fingerprint=document["definition_fingerprint"],
            lifecycle_status=ScenarioLifecycleStatus(document["lifecycle_status"]),
            publication_status=ScenarioPublicationStatus(
                document["publication_status"]
            ),
            state_revision=document["state_revision"],
            created_at=document["created_at"],
            updated_at=document["updated_at"],
        )
    except (TypeError, ValueError) as exc:
        raise ScenarioStoreContractError("stored scenario version is invalid") from exc
    _require_exact_identity(
        document,
        {
            "tenant_id": record.tenant_id,
            "lane": record.lane.value,
            "scenario_key": scenario_ref_key(record.scenario_ref),
        },
        name="scenario version",
    )
    return record


def scenario_assignment_document(assignment: ScenarioAssignment) -> dict[str, object]:
    if not isinstance(assignment, ScenarioAssignment):
        raise ScenarioStoreContractError(
            "scenario assignment codec requires a strict ScenarioAssignment"
        )
    return {
        "_id": {
            "tenant_id": assignment.tenant_id,
            "assignment_key": assignment.assignment_key,
        },
        "schema_version": assignment.schema_version,
        "tenant_id": assignment.tenant_id,
        "assignment_key": assignment.assignment_key,
        "scenario_ref": (
            assignment.scenario_ref.model_dump(mode="json")
            if assignment.scenario_ref is not None
            else None
        ),
        "scenario_state_revision": assignment.scenario_state_revision,
        "assignment_revision": assignment.assignment_revision,
        "created_at": assignment.created_at,
        "updated_at": assignment.updated_at,
    }


def scenario_assignment_from_document(document: Mapping[str, Any]) -> ScenarioAssignment:
    _require_exact_fields(document, _ASSIGNMENT_FIELDS, name="scenario assignment")
    try:
        raw_ref = document["scenario_ref"]
        scenario_ref = (
            VersionedRef.model_validate_json(json.dumps(raw_ref, ensure_ascii=False))
            if raw_ref is not None
            else None
        )
        assignment = ScenarioAssignment(
            schema_version=document["schema_version"],
            tenant_id=document["tenant_id"],
            assignment_key=document["assignment_key"],
            scenario_ref=scenario_ref,
            scenario_state_revision=document["scenario_state_revision"],
            assignment_revision=document["assignment_revision"],
            created_at=document["created_at"],
            updated_at=document["updated_at"],
        )
    except (TypeError, ValueError) as exc:
        raise ScenarioStoreContractError("stored scenario assignment is invalid") from exc
    _require_exact_identity(
        document,
        {
            "tenant_id": assignment.tenant_id,
            "assignment_key": assignment.assignment_key,
        },
        name="scenario assignment",
    )
    return assignment


def scenario_lifecycle_document(record: ScenarioLifecycleLedgerRecord) -> dict[str, object]:
    if not isinstance(record, ScenarioLifecycleLedgerRecord):
        raise ScenarioStoreContractError(
            "scenario lifecycle codec requires a strict ledger record"
        )
    command = record.execution.command
    return {
        "_id": {
            "tenant_id": record.tenant_id,
            "lane": record.lane.value,
            "idempotency_key": record.idempotency_key,
        },
        "schema_version": record.schema_version,
        "tenant_id": record.tenant_id,
        "lane": record.lane.value,
        "idempotency_key": record.idempotency_key,
        "command_id": command.command_id,
        "operation": command.operation.value,
        "scenario_key": scenario_ref_key(command.scenario_ref),
        "execution_fingerprint": record.execution_fingerprint,
        "stable_execution_fingerprint": record.stable_execution_fingerprint,
        "execution": record.execution.model_dump(mode="json"),
        "receipt": record.receipt.model_dump(mode="json"),
        "completed_at": record.receipt.completed_at,
    }


def scenario_lifecycle_from_document(
    document: Mapping[str, Any],
) -> ScenarioLifecycleLedgerRecord:
    _require_exact_fields(document, _LIFECYCLE_FIELDS, name="scenario lifecycle ledger")
    try:
        execution = ScenarioLifecycleExecution.model_validate_json(
            json.dumps(document["execution"], ensure_ascii=False)
        )
        receipt = ScenarioLifecycleReceipt.model_validate_json(
            json.dumps(document["receipt"], ensure_ascii=False)
        )
        record = ScenarioLifecycleLedgerRecord(
            schema_version=document["schema_version"],
            tenant_id=document["tenant_id"],
            lane=ScenarioRuntimeLane(document["lane"]),
            idempotency_key=document["idempotency_key"],
            execution_fingerprint=document["execution_fingerprint"],
            stable_execution_fingerprint=document[
                "stable_execution_fingerprint"
            ],
            execution=execution,
            receipt=receipt,
        )
    except (TypeError, ValueError) as exc:
        raise ScenarioStoreContractError(
            "stored scenario lifecycle ledger is invalid"
        ) from exc
    command = record.execution.command
    _require_exact_identity(
        document,
        {
            "tenant_id": record.tenant_id,
            "lane": record.lane.value,
            "idempotency_key": record.idempotency_key,
        },
        name="scenario lifecycle ledger",
    )
    if (
        document["command_id"] != command.command_id
        or document["operation"] != command.operation.value
        or document["scenario_key"] != scenario_ref_key(command.scenario_ref)
        or document["completed_at"] != record.receipt.completed_at
    ):
        raise ScenarioStoreContractError(
            "stored scenario lifecycle index fields differ from its artifacts"
        )
    return record


def _require_exact_fields(
    document: Mapping[str, Any],
    expected: frozenset[str],
    *,
    name: str,
) -> None:
    if not isinstance(document, Mapping):
        raise ScenarioStoreContractError(f"stored {name} must be a document")
    actual = frozenset(document)
    if actual != expected:
        raise ScenarioStoreContractError(f"stored {name} fields differ from the codec")


def _require_exact_identity(
    document: Mapping[str, Any],
    expected: Mapping[str, object],
    *,
    name: str,
) -> None:
    identity = document.get("_id")
    if not isinstance(identity, Mapping) or dict(identity) != dict(expected):
        raise ScenarioStoreContractError(f"stored {name} identity differs from the codec")
