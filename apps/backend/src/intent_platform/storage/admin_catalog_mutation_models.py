from __future__ import annotations

from typing import Literal

from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigReceipt,
    AdminConfigResourceKind,
)
from intent_platform.domain.base import ContractModel, Fingerprint, OpaqueId
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.business_models import PromotionRecord
from intent_platform.storage.identity import UserRecord


class AdminCatalogMutationContractError(RuntimeError):
    """A stored outcome or ledger record contradicts its authorized command."""


class UserMutationOutcome(ContractModel):
    """Receipt-backed user outcome; only a completed receipt is success."""

    receipt: AdminConfigReceipt
    user: UserRecord | None = None

    def validate_for(self, execution: AdminConfigExecution) -> None:
        _validate_receipt(execution, self.receipt)
        target = execution.command.target
        if target.resource_kind != AdminConfigResourceKind.USER:
            raise AdminCatalogMutationContractError("user outcome targets another resource")
        if self.user is not None and (
            self.user.tenant_id != target.tenant_id or self.user.user_id != target.resource_id
        ):
            raise AdminCatalogMutationContractError("user outcome crossed its target scope")
        if self.receipt.status == ReceiptStatus.COMPLETED:
            if (
                self.user is None
                or self.user.revision != self.receipt.after_revision
                or self.user.canonical_fingerprint() != self.receipt.result_fingerprint
            ):
                raise AdminCatalogMutationContractError(
                    "completed user receipt lacks its exact result snapshot"
                )
        elif self.user is not None and self.user.revision != self.receipt.before_revision:
            raise AdminCatalogMutationContractError(
                "non-completed user outcome changed the observed revision"
            )


class UserMutationLedgerRecord(ContractModel):
    """Exact user replay material stored in the shared admin-config ledger."""

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: OpaqueId
    resource_kind: AdminConfigResourceKind = AdminConfigResourceKind.USER
    idempotency_key: OpaqueId
    execution_fingerprint: Fingerprint
    execution: AdminConfigExecution
    outcome: UserMutationOutcome

    def validate_record(self) -> None:
        if (
            self.resource_kind != AdminConfigResourceKind.USER
            or self.execution.command.target.resource_kind != AdminConfigResourceKind.USER
            or self.execution.command.tenant_id != self.tenant_id
            or self.execution.command.idempotency_key != self.idempotency_key
            or self.execution.semantic_fingerprint() != self.execution_fingerprint
        ):
            raise AdminCatalogMutationContractError(
                "user mutation ledger index fields contradict its execution"
            )
        self.outcome.validate_for(self.execution)


class PromotionMutationOutcome(ContractModel):
    """Receipt-backed promotion outcome; only completed is success."""

    receipt: AdminConfigReceipt
    promotion: PromotionRecord | None = None

    def validate_for(self, execution: AdminConfigExecution) -> None:
        _validate_receipt(execution, self.receipt)
        target = execution.command.target
        if target.resource_kind != AdminConfigResourceKind.PROMOTION:
            raise AdminCatalogMutationContractError("promotion outcome targets another resource")
        if self.promotion is not None and (
            self.promotion.tenant_id != target.tenant_id
            or self.promotion.promotion_id != target.resource_id
        ):
            raise AdminCatalogMutationContractError("promotion outcome crossed its target scope")
        if self.receipt.status == ReceiptStatus.COMPLETED:
            if (
                self.promotion is None
                or self.promotion.revision != self.receipt.after_revision
                or self.promotion.canonical_fingerprint() != self.receipt.result_fingerprint
            ):
                raise AdminCatalogMutationContractError(
                    "completed promotion receipt lacks its exact result snapshot"
                )
        elif self.promotion is not None and self.promotion.revision != self.receipt.before_revision:
            raise AdminCatalogMutationContractError(
                "non-completed promotion outcome changed the observed revision"
            )


class PromotionMutationLedgerRecord(ContractModel):
    """Exact promotion replay material stored in the shared admin-config ledger."""

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: OpaqueId
    resource_kind: AdminConfigResourceKind = AdminConfigResourceKind.PROMOTION
    idempotency_key: OpaqueId
    execution_fingerprint: Fingerprint
    execution: AdminConfigExecution
    outcome: PromotionMutationOutcome

    def validate_record(self) -> None:
        if (
            self.resource_kind != AdminConfigResourceKind.PROMOTION
            or self.execution.command.target.resource_kind != AdminConfigResourceKind.PROMOTION
            or self.execution.command.tenant_id != self.tenant_id
            or self.execution.command.idempotency_key != self.idempotency_key
            or self.execution.semantic_fingerprint() != self.execution_fingerprint
        ):
            raise AdminCatalogMutationContractError(
                "promotion mutation ledger index fields contradict its execution"
            )
        self.outcome.validate_for(self.execution)


def _validate_receipt(
    execution: AdminConfigExecution,
    receipt: AdminConfigReceipt,
) -> None:
    if not isinstance(receipt, AdminConfigReceipt):
        raise AdminCatalogMutationContractError("mutation store returned a non-receipt")
    if (
        receipt.tenant_id != execution.command.tenant_id
        or receipt.command_ref != execution.command.to_ref()
        or receipt.operation != execution.command.operation
        or receipt.target != execution.command.target
        or receipt.idempotency_key != execution.command.idempotency_key
    ):
        raise AdminCatalogMutationContractError("mutation receipt contradicts its command")
