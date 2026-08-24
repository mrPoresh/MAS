"""Migrate pre-lane scenario storage to the strict 1.0 durable contract.

Run with API/workers stopped. Version lane is inferred only from the immutable
definition shape. Legacy lifecycle chains can be rewritten automatically only
for the deterministic system seed, whose authenticator is code-owned; missing
authentication authority for any other legacy actor requires explicit
remediation rather than inventing audit evidence.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from intent_platform.application.scenario_versions import (
    ScenarioAssignment,
    ScenarioLifecycleLedgerRecord,
    ScenarioRuntimeLane,
    ScenarioStoreContractError,
    ScenarioVersionProvenance,
    ScenarioVersionRecord,
    require_lane_compatible_definition,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminRole,
    ScenarioLifecycleAuthorizationRecord,
    ScenarioLifecycleCommand,
    ScenarioLifecycleExecution,
    ScenarioLifecycleOperation,
    ScenarioLifecycleProposal,
    ScenarioLifecycleReceipt,
    expected_scenario_authorization_id,
    expected_scenario_command_id,
    expected_scenario_proposal_id,
    expected_scenario_receipt_id,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)
from intent_platform.storage.scenario_codec import (
    scenario_assignment_document,
    scenario_assignment_from_document,
    scenario_lifecycle_document,
    scenario_lifecycle_from_document,
    scenario_ref_key,
    scenario_version_document,
    scenario_version_from_document,
)

DEFAULT_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
DEFAULT_DATABASE = "intent_platform"

_VERSIONS = "scenario_versions"
_ASSIGNMENTS = "scenario_assignments"
_LIFECYCLE = "scenario_lifecycle_receipts"
_VERSION_CURRENT_FIELDS = frozenset(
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
_VERSION_LEGACY_FIELDS = _VERSION_CURRENT_FIELDS - {
    "schema_version",
    "lane",
    "provenance",
}
_ASSIGNMENT_CURRENT_FIELDS = frozenset(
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
_ASSIGNMENT_LEGACY_FIELDS = _ASSIGNMENT_CURRENT_FIELDS - {"schema_version"}
_LIFECYCLE_CURRENT_FIELDS = frozenset(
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
_LIFECYCLE_LEGACY_FIELDS = _LIFECYCLE_CURRENT_FIELDS - {
    "schema_version",
    "lane",
    "stable_execution_fingerprint",
}
_SEED_ACTOR = "system-scenario-seed"
_SEED_AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="system-scenario-seed",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:system-scenario-seed:1.0.0"),
)


@dataclass(frozen=True, slots=True)
class ScenarioStorageMigration:
    migrated: int
    already_current: int
    remediation_required: int


def migrate(database: Any, client: Any) -> ScenarioStorageMigration:
    """Migrate safe legacy records and report records needing human authority."""

    migrated = 0
    already_current = 0
    remediation_required = 0
    lanes_by_version: dict[tuple[str, str], set[ScenarioRuntimeLane]] = {}

    versions = database[_VERSIONS]
    for raw in list(versions.find({})):
        if not isinstance(raw, Mapping):
            raise TypeError("a stored scenario version must be a document")
        document = dict(raw)
        fields = frozenset(document)
        if fields == _VERSION_CURRENT_FIELDS:
            try:
                record = _current_version_without_identity(document)
            except (KeyError, TypeError, ValueError, ScenarioStoreContractError):
                remediation_required += 1
                continue
        elif fields == _VERSION_LEGACY_FIELDS:
            try:
                record = _legacy_version(document)
            except (KeyError, TypeError, ValueError, ScenarioStoreContractError):
                remediation_required += 1
                continue
        else:
            remediation_required += 1
            continue
        canonical = scenario_version_document(record)
        if document == canonical:
            scenario_version_from_document(document)
            already_current += 1
        elif _install_canonical_document(
            versions,
            source=document,
            canonical=canonical,
            client=client,
        ):
            migrated += 1
        else:
            remediation_required += 1
            continue
        key = (record.tenant_id, scenario_ref_key(record.scenario_ref))
        lanes_by_version.setdefault(key, set()).add(record.lane)

    assignments = database[_ASSIGNMENTS]
    for raw in list(assignments.find({})):
        if not isinstance(raw, Mapping):
            raise TypeError("a stored scenario assignment must be a document")
        document = dict(raw)
        fields = frozenset(document)
        if fields == _ASSIGNMENT_CURRENT_FIELDS:
            try:
                assignment = _current_assignment_without_identity(document)
            except (KeyError, TypeError, ValueError, ScenarioStoreContractError):
                remediation_required += 1
                continue
        elif fields == _ASSIGNMENT_LEGACY_FIELDS:
            try:
                assignment = _legacy_assignment(document)
            except (KeyError, TypeError, ValueError, ScenarioStoreContractError):
                remediation_required += 1
                continue
        else:
            remediation_required += 1
            continue
        if not _assignment_targets_lane(assignment, lanes_by_version):
            remediation_required += 1
            continue
        canonical = scenario_assignment_document(assignment)
        if document == canonical:
            scenario_assignment_from_document(document)
            already_current += 1
        elif _install_canonical_document(
            assignments,
            source=document,
            canonical=canonical,
            client=client,
        ):
            migrated += 1
        else:
            remediation_required += 1

    lifecycle = database[_LIFECYCLE]
    for raw in list(lifecycle.find({})):
        if not isinstance(raw, Mapping):
            raise TypeError("a stored scenario lifecycle receipt must be a document")
        document = dict(raw)
        fields = frozenset(document)
        if fields == _LIFECYCLE_CURRENT_FIELDS:
            try:
                lifecycle_record = _current_lifecycle_without_identity(document)
            except (KeyError, TypeError, ValueError, ScenarioStoreContractError):
                remediation_required += 1
                continue
        elif fields == _LIFECYCLE_LEGACY_FIELDS:
            key = (
                str(document.get("tenant_id", "")),
                str(document.get("scenario_key", "")),
            )
            possible_lanes = lanes_by_version.get(key, set())
            if len(possible_lanes) != 1:
                remediation_required += 1
                continue
            try:
                lifecycle_record = _legacy_seed_lifecycle(
                    document,
                    lane=next(iter(possible_lanes)),
                )
            except (KeyError, TypeError, ValueError, ScenarioStoreContractError):
                remediation_required += 1
                continue
        else:
            remediation_required += 1
            continue
        key = (
            lifecycle_record.tenant_id,
            scenario_ref_key(lifecycle_record.receipt.scenario_ref),
        )
        if lifecycle_record.lane not in lanes_by_version.get(key, set()):
            remediation_required += 1
            continue
        canonical = scenario_lifecycle_document(lifecycle_record)
        if document == canonical:
            scenario_lifecycle_from_document(document)
            already_current += 1
        elif _install_canonical_document(
            lifecycle,
            source=document,
            canonical=canonical,
            client=client,
        ):
            migrated += 1
        else:
            remediation_required += 1

    return ScenarioStorageMigration(
        migrated=migrated,
        already_current=already_current,
        remediation_required=remediation_required,
    )


def _legacy_version(document: Mapping[str, Any]) -> ScenarioVersionRecord:
    definition = ScenarioDefinition.model_validate_json(
        json.dumps(document["definition"], ensure_ascii=False)
    )
    ref = VersionedRef.model_validate_json(
        json.dumps(document["scenario_ref"], ensure_ascii=False)
    )
    if definition.scenario_ref != ref or document["scenario_key"] != scenario_ref_key(ref):
        raise ValueError("legacy scenario version ref differs from its definition")
    lane, provenance = _infer_lane(definition)
    record = ScenarioVersionRecord(
        tenant_id=document["tenant_id"],
        lane=lane,
        provenance=provenance,
        definition=definition,
        definition_fingerprint=document["definition_fingerprint"],
        lifecycle_status=ScenarioLifecycleStatus(document["lifecycle_status"]),
        publication_status=ScenarioPublicationStatus(document["publication_status"]),
        state_revision=document["state_revision"],
        created_at=document["created_at"],
        updated_at=document["updated_at"],
    )
    # Re-run the current exact codec against a canonical current projection.
    scenario_version_from_document(scenario_version_document(record))
    return record


def _infer_lane(
    definition: ScenarioDefinition,
) -> tuple[ScenarioRuntimeLane, ScenarioVersionProvenance]:
    candidates = (
        (ScenarioRuntimeLane.READ, ScenarioVersionProvenance.AUTHORITY_FREE),
        (ScenarioRuntimeLane.ACTION, ScenarioVersionProvenance.CODE_OWNED),
    )
    matched: list[tuple[ScenarioRuntimeLane, ScenarioVersionProvenance]] = []
    for lane, provenance in candidates:
        try:
            require_lane_compatible_definition(
                definition,
                lane=lane,
                provenance=provenance,
            )
        except ScenarioStoreContractError:
            continue
        matched.append((lane, provenance))
    if len(matched) != 1:
        raise ValueError("legacy scenario version lane cannot be inferred safely")
    return matched[0]


def _legacy_assignment(document: Mapping[str, Any]) -> ScenarioAssignment:
    lane = ScenarioRuntimeLane(document["assignment_key"])
    raw_ref = document["scenario_ref"]
    scenario_ref = (
        VersionedRef.model_validate_json(json.dumps(raw_ref, ensure_ascii=False))
        if raw_ref is not None
        else None
    )
    assignment = ScenarioAssignment(
        tenant_id=document["tenant_id"],
        assignment_key=lane.value,
        scenario_ref=scenario_ref,
        scenario_state_revision=document["scenario_state_revision"],
        assignment_revision=document["assignment_revision"],
        created_at=document["created_at"],
        updated_at=document["updated_at"],
    )
    scenario_assignment_from_document(scenario_assignment_document(assignment))
    return assignment


def _current_version_without_identity(
    document: Mapping[str, Any],
) -> ScenarioVersionRecord:
    candidate = dict(document)
    candidate["_id"] = {
        "tenant_id": document["tenant_id"],
        "lane": document["lane"],
        "scenario_key": document["scenario_key"],
    }
    return scenario_version_from_document(candidate)


def _current_assignment_without_identity(
    document: Mapping[str, Any],
) -> ScenarioAssignment:
    candidate = dict(document)
    candidate["_id"] = {
        "tenant_id": document["tenant_id"],
        "assignment_key": document["assignment_key"],
    }
    return scenario_assignment_from_document(candidate)


def _current_lifecycle_without_identity(
    document: Mapping[str, Any],
) -> ScenarioLifecycleLedgerRecord:
    candidate = dict(document)
    candidate["_id"] = {
        "tenant_id": document["tenant_id"],
        "lane": document["lane"],
        "idempotency_key": document["idempotency_key"],
    }
    return scenario_lifecycle_from_document(candidate)


def _assignment_targets_lane(
    assignment: ScenarioAssignment,
    lanes_by_version: Mapping[tuple[str, str], set[ScenarioRuntimeLane]],
) -> bool:
    if assignment.scenario_ref is None:
        return True
    try:
        lane = ScenarioRuntimeLane(assignment.assignment_key)
    except ValueError:
        return False
    key = (assignment.tenant_id, scenario_ref_key(assignment.scenario_ref))
    return lane in lanes_by_version.get(key, set())


def _legacy_seed_lifecycle(
    document: Mapping[str, Any],
    *,
    lane: ScenarioRuntimeLane,
) -> ScenarioLifecycleLedgerRecord:
    raw_execution = document["execution"]
    if not isinstance(raw_execution, Mapping):
        raise TypeError("legacy lifecycle execution must be a document")
    raw_proposal = raw_execution["proposal"]
    if not isinstance(raw_proposal, Mapping) or raw_proposal.get("actor_id") != _SEED_ACTOR:
        raise ValueError("legacy lifecycle authentication authority is unavailable")
    proposal_payload = dict(raw_proposal)
    proposal_payload.update(
        {
            "schema_version": "1.0",
            "authenticator_ref": _SEED_AUTHENTICATOR.model_dump(mode="json"),
            "authenticated_at": proposal_payload["requested_at"],
        }
    )
    proposal_payload["proposal_id"] = expected_scenario_proposal_id(
        tenant_id=proposal_payload["tenant_id"],
        actor_id=proposal_payload["actor_id"],
        actor_role=ScenarioAdminRole(proposal_payload["actor_role"]),
        authenticator_ref=_SEED_AUTHENTICATOR,
        operation=ScenarioLifecycleOperation(proposal_payload["operation"]),
        scenario_ref=VersionedRef.model_validate_json(
            json.dumps(proposal_payload["scenario_ref"], ensure_ascii=False)
        ),
        expected_revision=proposal_payload["expected_revision"],
        idempotency_key=proposal_payload["idempotency_key"],
        reason_code=proposal_payload["reason_code"],
        definition_fingerprint=proposal_payload["definition_fingerprint"],
    )
    proposal = ScenarioLifecycleProposal.model_validate_json(
        json.dumps(proposal_payload, ensure_ascii=False)
    )

    raw_authorization = raw_execution["authorization"]
    if not isinstance(raw_authorization, Mapping):
        raise TypeError("legacy lifecycle authorization must be a document")
    authorization_payload = dict(raw_authorization)
    proposal_ref = proposal.to_ref()
    policy_ref = VersionedRef.model_validate_json(
        json.dumps(authorization_payload["policy_ref"], ensure_ascii=False)
    )
    authorization_payload.update(
        {
            "schema_version": "1.0",
            "authorization_id": expected_scenario_authorization_id(
                tenant_id=proposal.tenant_id,
                proposal_ref=proposal_ref,
                policy_ref=policy_ref,
            ),
            "proposal_ref": proposal_ref.model_dump(mode="json"),
            "proposal_fingerprint": proposal.stable_fingerprint(),
            "authenticator_ref": _SEED_AUTHENTICATOR.model_dump(mode="json"),
        }
    )
    authorization = ScenarioLifecycleAuthorizationRecord.model_validate_json(
        json.dumps(authorization_payload, ensure_ascii=False)
    )

    raw_command = raw_execution["command"]
    if not isinstance(raw_command, Mapping):
        raise TypeError("legacy lifecycle command must be a document")
    command_payload = dict(raw_command)
    authorization_ref = authorization.to_ref()
    command_payload.update(
        {
            "schema_version": "1.0",
            "command_id": expected_scenario_command_id(
                tenant_id=proposal.tenant_id,
                proposal_ref=proposal_ref,
                authorization_ref=authorization_ref,
            ),
            "proposal_ref": proposal_ref.model_dump(mode="json"),
            "authorization_ref": authorization_ref.model_dump(mode="json"),
        }
    )
    command = ScenarioLifecycleCommand.model_validate_json(
        json.dumps(command_payload, ensure_ascii=False)
    )
    execution = ScenarioLifecycleExecution(
        proposal=proposal,
        authorization=authorization,
        command=command,
    )

    raw_receipt = document["receipt"]
    if not isinstance(raw_receipt, Mapping):
        raise TypeError("legacy lifecycle receipt must be a document")
    receipt_payload = dict(raw_receipt)
    command_ref = command.to_ref()
    receipt_payload.update(
        {
            "schema_version": "1.0",
            "receipt_id": expected_scenario_receipt_id(
                tenant_id=proposal.tenant_id,
                command_ref=command_ref,
            ),
            "command_ref": command_ref.model_dump(mode="json"),
        }
    )
    receipt = ScenarioLifecycleReceipt.model_validate_json(
        json.dumps(receipt_payload, ensure_ascii=False)
    )
    return ScenarioLifecycleLedgerRecord(
        tenant_id=proposal.tenant_id,
        lane=lane,
        idempotency_key=command.idempotency_key,
        execution_fingerprint=execution.canonical_fingerprint(),
        stable_execution_fingerprint=execution.stable_fingerprint(),
        execution=execution,
        receipt=receipt,
    )


def _install_canonical_document(
    collection: Any,
    *,
    source: Mapping[str, Any],
    canonical: Mapping[str, object],
    client: Any,
) -> bool:
    """Atomically replace a legacy identity without ever losing its source."""

    source_id = source.get("_id")
    canonical_id = canonical.get("_id")
    if source_id is None or canonical_id is None:
        raise ValueError("scenario migration requires source and canonical identities")
    try:
        with client.start_session() as session, session.start_transaction():
            persisted = collection.find_one({"_id": source_id}, session=session)
            target = collection.find_one({"_id": canonical_id}, session=session)
            if persisted is None:
                return target is not None and dict(target) == dict(canonical)
            if dict(persisted) != dict(source):
                raise RuntimeError("scenario document changed while migration ran")

            if source_id != canonical_id and target is not None:
                if dict(target) != dict(canonical):
                    return False
                deleted = collection.delete_one({"_id": source_id}, session=session)
                if getattr(deleted, "deleted_count", None) != 1:
                    raise RuntimeError("legacy scenario identity could not be removed")
                return True

            deleted = collection.delete_one({"_id": source_id}, session=session)
            if getattr(deleted, "deleted_count", None) != 1:
                raise RuntimeError("legacy scenario identity could not be replaced")
            collection.insert_one(dict(canonical), session=session)
            installed = collection.find_one({"_id": canonical_id}, session=session)
            if installed is None or dict(installed) != dict(canonical):
                raise RuntimeError("canonical scenario identity was not installed exactly")
            return True
    except Exception as exc:
        if getattr(exc, "code", None) == 11000:
            return False
        raise


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Migrate scenario storage to schema/lane-aware contract 1.0.",
    )
    parser.add_argument("--uri", default=DEFAULT_URI)
    parser.add_argument("--database", default=DEFAULT_DATABASE)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _argument_parser().parse_args(argv)
    from pymongo import MongoClient

    client: Any = MongoClient(arguments.uri, tz_aware=True, serverSelectionTimeoutMS=5_000)
    try:
        result = migrate(client[arguments.database], client)
    finally:
        client.close()
    print(f"scenario records migrated: {result.migrated}")
    print(f"scenario records already current: {result.already_current}")
    print(f"scenario records requiring remediation: {result.remediation_required}")
    return 0 if result.remediation_required == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
