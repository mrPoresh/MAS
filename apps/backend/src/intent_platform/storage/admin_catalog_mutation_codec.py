from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigReceipt,
    AdminConfigResourceKind,
)
from intent_platform.storage.admin_catalog_mutation_models import (
    AdminCatalogMutationContractError,
    PromotionMutationLedgerRecord,
    PromotionMutationOutcome,
    UserMutationLedgerRecord,
    UserMutationOutcome,
)
from intent_platform.storage.business_models import PromotionRecord
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.identity import UserRecord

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


def user_mutation_ledger_document(
    record: UserMutationLedgerRecord,
) -> dict[str, object]:
    if not isinstance(record, UserMutationLedgerRecord):
        raise RepositoryContractError(
            "admin config codec requires a strict user mutation ledger record"
        )
    record.validate_record()
    return _ledger_document(
        record=record,
        result=(
            record.outcome.user.model_dump(mode="json") if record.outcome.user is not None else None
        ),
    )


def user_mutation_ledger_from_document(
    document: Mapping[str, Any],
) -> UserMutationLedgerRecord:
    values = _decoded_ledger(document, expected_kind=AdminConfigResourceKind.USER)
    try:
        raw_result = values["result"]
        user = (
            UserRecord.model_validate_json(json.dumps(raw_result, ensure_ascii=False))
            if raw_result is not None
            else None
        )
        record = UserMutationLedgerRecord(
            schema_version=values["schema_version"],
            tenant_id=values["tenant_id"],
            resource_kind=AdminConfigResourceKind(values["resource_kind"]),
            idempotency_key=values["idempotency_key"],
            execution_fingerprint=values["execution_fingerprint"],
            execution=values["execution"],
            outcome=UserMutationOutcome(receipt=values["receipt"], user=user),
        )
        record.validate_record()
    except (TypeError, ValueError, AdminCatalogMutationContractError) as exc:
        raise RepositoryContractError("stored user mutation ledger is invalid") from exc
    _validate_index_fields(values, record=record)
    return record


def promotion_mutation_ledger_document(
    record: PromotionMutationLedgerRecord,
) -> dict[str, object]:
    if not isinstance(record, PromotionMutationLedgerRecord):
        raise RepositoryContractError(
            "admin config codec requires a strict promotion mutation ledger record"
        )
    record.validate_record()
    return _ledger_document(
        record=record,
        result=(
            record.outcome.promotion.model_dump(mode="json")
            if record.outcome.promotion is not None
            else None
        ),
    )


def promotion_mutation_ledger_from_document(
    document: Mapping[str, Any],
) -> PromotionMutationLedgerRecord:
    values = _decoded_ledger(
        document,
        expected_kind=AdminConfigResourceKind.PROMOTION,
    )
    try:
        raw_result = values["result"]
        promotion = (
            PromotionRecord.model_validate_json(json.dumps(raw_result, ensure_ascii=False))
            if raw_result is not None
            else None
        )
        record = PromotionMutationLedgerRecord(
            schema_version=values["schema_version"],
            tenant_id=values["tenant_id"],
            resource_kind=AdminConfigResourceKind(values["resource_kind"]),
            idempotency_key=values["idempotency_key"],
            execution_fingerprint=values["execution_fingerprint"],
            execution=values["execution"],
            outcome=PromotionMutationOutcome(
                receipt=values["receipt"],
                promotion=promotion,
            ),
        )
        record.validate_record()
    except (TypeError, ValueError, AdminCatalogMutationContractError) as exc:
        raise RepositoryContractError("stored promotion mutation ledger is invalid") from exc
    _validate_index_fields(values, record=record)
    return record


def _ledger_document(
    *,
    record: UserMutationLedgerRecord | PromotionMutationLedgerRecord,
    result: object,
) -> dict[str, object]:
    command = record.execution.command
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
        "result": result,
        "completed_at": record.outcome.receipt.completed_at,
    }


def _decoded_ledger(
    document: Mapping[str, Any],
    *,
    expected_kind: AdminConfigResourceKind,
) -> dict[str, Any]:
    if not isinstance(document, Mapping):
        raise RepositoryContractError("stored admin mutation ledger must be a document")
    if frozenset(document) != _LEDGER_FIELDS:
        raise RepositoryContractError("stored admin mutation ledger fields differ from the codec")
    values = dict(document)
    if values["resource_kind"] != expected_kind.value:
        raise RepositoryContractError("stored admin mutation ledger has another resource kind")
    try:
        values["execution"] = AdminConfigExecution.model_validate_json(
            json.dumps(values["execution"], ensure_ascii=False)
        )
        values["receipt"] = AdminConfigReceipt.model_validate_json(
            json.dumps(values["receipt"], ensure_ascii=False)
        )
    except (TypeError, ValueError) as exc:
        raise RepositoryContractError("stored admin mutation artifacts are invalid") from exc
    return values


def _validate_index_fields(
    document: Mapping[str, Any],
    *,
    record: UserMutationLedgerRecord | PromotionMutationLedgerRecord,
) -> None:
    command = record.execution.command
    expected_id = {
        "tenant_id": record.tenant_id,
        "resource_kind": record.resource_kind.value,
        "idempotency_key": record.idempotency_key,
    }
    if (
        document["_id"] != expected_id
        or document["command_id"] != command.command_id
        or document["operation"] != command.operation.value
        or document["target_resource_id"] != command.target.resource_id
        or document["completed_at"] != record.outcome.receipt.completed_at
    ):
        raise RepositoryContractError(
            "stored admin mutation ledger index fields contradict its artifacts"
        )
