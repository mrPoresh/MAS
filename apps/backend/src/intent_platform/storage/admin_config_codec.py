from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from intent_platform.application.admin_bonuses import (
    BonusMutationLedgerRecord,
    BonusMutationOutcome,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigReceipt,
    AdminConfigResourceKind,
)
from intent_platform.storage.business_codec import (
    bonus_from_document,
    business_document_payload,
)
from intent_platform.storage.errors import RepositoryContractError

_LEDGER_FIELDS = frozenset(
    {
        "_id",
        "schema_version",
        "tenant_id",
        "resource_kind",
        "idempotency_key",
        "command_id",
        "operation",
        "target_resource_id",
        "execution_fingerprint",
        "execution",
        "receipt",
        "result",
        "completed_at",
    }
)


def bonus_mutation_ledger_document(
    record: BonusMutationLedgerRecord,
) -> dict[str, object]:
    if not isinstance(record, BonusMutationLedgerRecord):
        raise RepositoryContractError(
            "admin config codec requires a strict bonus mutation ledger record"
        )
    record.validate_record()
    command = record.execution.command
    bonus = record.outcome.bonus
    return {
        "_id": {
            "tenant_id": record.tenant_id,
            "resource_kind": record.resource_kind.value,
            "idempotency_key": record.idempotency_key,
        },
        "schema_version": record.schema_version,
        "tenant_id": record.tenant_id,
        "resource_kind": record.resource_kind.value,
        "idempotency_key": record.idempotency_key,
        "command_id": command.command_id,
        "operation": command.operation.value,
        "target_resource_id": command.target.resource_id,
        "execution_fingerprint": record.execution_fingerprint,
        "execution": record.execution.model_dump(mode="json"),
        "receipt": record.outcome.receipt.model_dump(mode="json"),
        "result": business_document_payload(bonus) if bonus is not None else None,
        "completed_at": record.outcome.receipt.completed_at,
    }


def bonus_mutation_ledger_from_document(
    document: Mapping[str, Any],
) -> BonusMutationLedgerRecord:
    _require_exact_fields(document)
    try:
        execution = AdminConfigExecution.model_validate_json(
            json.dumps(document["execution"], ensure_ascii=False)
        )
        receipt = AdminConfigReceipt.model_validate_json(
            json.dumps(document["receipt"], ensure_ascii=False)
        )
        raw_result = document["result"]
        bonus = bonus_from_document(raw_result) if raw_result is not None else None
        record = BonusMutationLedgerRecord(
            schema_version=document["schema_version"],
            tenant_id=document["tenant_id"],
            resource_kind=AdminConfigResourceKind(document["resource_kind"]),
            idempotency_key=document["idempotency_key"],
            execution_fingerprint=document["execution_fingerprint"],
            execution=execution,
            outcome=BonusMutationOutcome(receipt=receipt, bonus=bonus),
        )
        record.validate_record()
    except (TypeError, ValueError) as exc:
        raise RepositoryContractError(
            "stored bonus mutation ledger is invalid"
        ) from exc
    command = record.execution.command
    if (
        document["command_id"] != command.command_id
        or document["operation"] != command.operation.value
        or document["target_resource_id"] != command.target.resource_id
        or document["completed_at"] != record.outcome.receipt.completed_at
    ):
        raise RepositoryContractError(
            "stored bonus mutation ledger index fields contradict its artifacts"
        )
    expected_identity = {
        "tenant_id": record.tenant_id,
        "resource_kind": record.resource_kind.value,
        "idempotency_key": record.idempotency_key,
    }
    if document["_id"] != expected_identity:
        raise RepositoryContractError(
            "stored bonus mutation ledger identity contradicts its artifacts"
        )
    return record


def _require_exact_fields(document: Mapping[str, Any]) -> None:
    if not isinstance(document, Mapping):
        raise RepositoryContractError("stored bonus mutation ledger must be a document")
    if frozenset(document) != _LEDGER_FIELDS:
        raise RepositoryContractError(
            "stored bonus mutation ledger fields differ from the codec"
        )
