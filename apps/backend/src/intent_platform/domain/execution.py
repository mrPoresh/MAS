from __future__ import annotations

from typing import Annotated

from pydantic import Field, model_validator

from .base import (
    ArtifactModel,
    ArtifactRef,
    Fingerprint,
    OpaqueId,
    ReasonCode,
    UtcDateTime,
    VersionedRef,
)
from .decisions import (
    ActionArguments,
    RevisionFence,
    arguments_match_fence,
    expected_arguments_type,
)
from .enums import ActionName, ReceiptStatus


class ActionCommand(ArtifactModel):
    command_id: OpaqueId
    action: ActionName
    action_ref: VersionedRef
    arguments: ActionArguments
    proposal_ref: ArtifactRef
    authorization_ref: ArtifactRef
    action_binding_ref: VersionedRef
    revision_fence: RevisionFence
    idempotency_key: OpaqueId
    deadline_at: UtcDateTime
    dependency_fingerprint: Fingerprint

    @model_validator(mode="after")
    def validate_arguments(self) -> "ActionCommand":
        expected = expected_arguments_type(self.action)
        if not isinstance(self.arguments, expected):
            raise ValueError(f"{self.action} requires {expected.__name__}")
        if self.action_ref.kind != "action":
            raise ValueError("command action_ref must reference a published action")
        if self.action_binding_ref.kind != "action-binding":
            raise ValueError("command action_binding_ref must reference a binding")
        if not arguments_match_fence(self.action, self.arguments, self.revision_fence):
            raise ValueError("command arguments do not match the revision-fenced scope")
        return self


class ExecutionReceipt(ArtifactModel):
    receipt_id: OpaqueId
    command_ref: ArtifactRef
    executor_ref: VersionedRef
    action_binding_ref: VersionedRef
    idempotency_key: OpaqueId
    status: ReceiptStatus
    before_subject_revision: Annotated[int, Field(ge=0)]
    after_subject_revision: Annotated[int, Field(ge=0)]
    before_conversation_revision: Annotated[int, Field(ge=1)]
    after_conversation_revision: Annotated[int, Field(ge=1)]
    result_code: ReasonCode
    reconciliation_required: bool = False

    @model_validator(mode="after")
    def validate_receipt(self) -> "ExecutionReceipt":
        if self.after_subject_revision < self.before_subject_revision:
            raise ValueError("subject revision cannot move backwards")
        if self.after_conversation_revision < self.before_conversation_revision:
            raise ValueError("conversation revision cannot move backwards")
        if self.executor_ref.kind != "executor":
            raise ValueError("receipt executor_ref must reference an executor")
        if self.action_binding_ref.kind != "action-binding":
            raise ValueError("receipt action_binding_ref must reference a binding")
        if self.status == ReceiptStatus.AMBIGUOUS and not self.reconciliation_required:
            raise ValueError("ambiguous receipt requires reconciliation")
        if self.status == ReceiptStatus.COMPLETED and self.reconciliation_required:
            raise ValueError("completed receipt cannot require reconciliation")
        no_effect_statuses = {
            ReceiptStatus.FAILED,
            ReceiptStatus.CANCELLED,
            ReceiptStatus.REJECTED_STALE,
        }
        if self.status in no_effect_statuses and (
            self.after_subject_revision != self.before_subject_revision
            or self.after_conversation_revision
            != self.before_conversation_revision
        ):
            raise ValueError(
                "failed, cancelled, and stale receipts cannot attest a mutation"
            )
        if self.status in no_effect_statuses and self.reconciliation_required:
            raise ValueError("a known no-effect receipt cannot require reconciliation")
        return self
