from __future__ import annotations

from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .base import (
    ArtifactModel,
    ArtifactRef,
    ContractModel,
    Fingerprint,
    OpaqueId,
    ReasonCode,
    TenantScope,
    UtcDateTime,
    VersionedRef,
    fingerprint_artifact_refs,
)
from .enums import (
    ActionName,
    ApprovalStatus,
    AuthorizationDecision,
    IntentId,
    RiskLevel,
    VerificationDecision,
)


class RevisionFence(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    expected_conversation_revision: Annotated[int, Field(ge=1)]
    subject_id: OpaqueId
    expected_subject_revision: Annotated[int, Field(ge=0)]


class IntentVerification(ArtifactModel):
    intent_id: IntentId
    decision: VerificationDecision
    reason_codes: Annotated[tuple[ReasonCode, ...], Field(min_length=1)]
    evidence_refs: tuple[ArtifactRef, ...] = ()
    missing_facts: tuple[str, ...] = ()
    conflicting_facts: tuple[str, ...] = ()
    action_allowed: bool = False

    @model_validator(mode="after")
    def validate_action_flag(self) -> IntentVerification:
        if self.action_allowed and self.decision != VerificationDecision.APPROVED:
            raise ValueError("an action can be allowed only by an approved verification")
        if self.action_allowed and not self.evidence_refs:
            raise ValueError("an allowed action requires verified Evidence")
        return self


class VerificationResult(ArtifactModel):
    verifier_ref: VersionedRef
    policy_refs: tuple[VersionedRef, ...]
    intent_results: Annotated[
        tuple[IntentVerification, ...], Field(min_length=1, max_length=3)
    ]
    aggregate_decision: VerificationDecision
    evidence_bundle_fingerprint: Fingerprint

    @model_validator(mode="after")
    def validate_unique_intents(self) -> VerificationResult:
        intents = [result.intent_id for result in self.intent_results]
        if len(intents) != len(set(intents)):
            raise ValueError("verification result cannot repeat an intent")
        evidence_refs = tuple(
            evidence_ref
            for result in self.intent_results
            for evidence_ref in result.evidence_refs
        )
        evidence_keys = [
            (
                ref.tenant_id,
                ref.run_id,
                ref.artifact_kind,
                ref.artifact_id,
                ref.fingerprint,
            )
            for ref in evidence_refs
        ]
        if len(evidence_keys) != len(set(evidence_keys)):
            raise ValueError("verification result cannot repeat Evidence references")
        if fingerprint_artifact_refs(evidence_refs) != self.evidence_bundle_fingerprint:
            raise ValueError("Evidence bundle fingerprint does not match referenced Evidence")
        expected_aggregate = aggregate_verification_decision(
            tuple(result.decision for result in self.intent_results)
        )
        if self.aggregate_decision != expected_aggregate:
            raise ValueError("aggregate verification decision is inconsistent")
        return self


def aggregate_verification_decision(
    decisions: tuple[VerificationDecision, ...],
) -> VerificationDecision:
    """Apply a conservative, deterministic lattice to per-intent decisions."""

    if all(decision == VerificationDecision.APPROVED for decision in decisions):
        return VerificationDecision.APPROVED
    priority = (
        VerificationDecision.HANDOFF,
        VerificationDecision.REJECTED,
        VerificationDecision.NEEDS_CLARIFICATION,
        VerificationDecision.NEEDS_CONTEXT,
        VerificationDecision.INELIGIBLE,
    )
    return next(decision for decision in priority if decision in decisions)


class RequestBonusArgs(ContractModel):
    tenant_id: OpaqueId
    subject_id: OpaqueId


class MarkOperatorRequiredArgs(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    reason_code: ReasonCode


class StoreReplyArgs(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")]
    text: Annotated[str, StringConstraints(min_length=1, max_length=8_000)]


ActionArguments = RequestBonusArgs | MarkOperatorRequiredArgs | StoreReplyArgs


def expected_arguments_type(action: ActionName) -> type[ContractModel]:
    argument_types: dict[ActionName, type[ContractModel]] = {
        ActionName.REQUEST_BONUS: RequestBonusArgs,
        ActionName.MARK_OPERATOR_REQUIRED: MarkOperatorRequiredArgs,
        ActionName.STORE_REPLY: StoreReplyArgs,
    }
    return argument_types[action]


def arguments_match_fence(
    action: ActionName,
    arguments: ActionArguments,
    fence: RevisionFence,
) -> bool:
    if arguments.tenant_id != fence.tenant_id:
        return False
    if action == ActionName.REQUEST_BONUS:
        return isinstance(arguments, RequestBonusArgs) and arguments.subject_id == fence.subject_id
    return (
        isinstance(arguments, MarkOperatorRequiredArgs | StoreReplyArgs)
        and arguments.conversation_id == fence.conversation_id
    )


class ActionProposal(ArtifactModel):
    proposal_id: OpaqueId
    intent_id: IntentId
    action: ActionName
    action_ref: VersionedRef
    arguments: ActionArguments
    evidence_refs: Annotated[tuple[ArtifactRef, ...], Field(min_length=1)]
    verification_ref: ArtifactRef
    risk_level: RiskLevel
    revision_fence: RevisionFence
    idempotency_scope: OpaqueId
    arguments_fingerprint: Fingerprint

    @model_validator(mode="after")
    def validate_arguments(self) -> ActionProposal:
        expected = expected_arguments_type(self.action)
        if not isinstance(self.arguments, expected):
            raise ValueError(f"{self.action} requires {expected.__name__}")
        if self.action_ref.kind != "action":
            raise ValueError("proposal action_ref must reference a published action")
        if not arguments_match_fence(self.action, self.arguments, self.revision_fence):
            raise ValueError("action arguments do not match the revision-fenced scope")
        if self.arguments.canonical_fingerprint() != self.arguments_fingerprint:
            raise ValueError("arguments fingerprint does not match arguments")
        return self


class AuthorizationRecord(ArtifactModel):
    authorization_id: OpaqueId
    proposal_ref: ArtifactRef
    proposal_fingerprint: Fingerprint
    decision: AuthorizationDecision
    policy_refs: Annotated[tuple[VersionedRef, ...], Field(min_length=1)]
    checked_scope: TenantScope
    checked_subject_id: OpaqueId
    checked_revision_fence: RevisionFence
    risk_level: RiskLevel
    reason_codes: Annotated[tuple[ReasonCode, ...], Field(min_length=1)]
    valid_until: UtcDateTime
    emergency_deny_epoch: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def prohibited_risk_is_never_allowed(self) -> AuthorizationRecord:
        if (
            self.risk_level == RiskLevel.PROHIBITED
            and self.decision == AuthorizationDecision.ALLOWED
        ):
            raise ValueError("prohibited risk cannot receive an allowed authorization")
        return self


class ApproverPrincipal(ContractModel):
    """Server-authenticated principal supplied separately from approval payload data."""

    tenant_id: OpaqueId
    principal_id: OpaqueId
    roles: Annotated[tuple[OpaqueId, ...], Field(min_length=1)]
    authenticator_ref: VersionedRef
    authenticated_at: UtcDateTime

    @model_validator(mode="after")
    def validate_principal(self) -> ApproverPrincipal:
        if len(self.roles) != len(set(self.roles)):
            raise ValueError("approver principal cannot repeat roles")
        if self.authenticator_ref.kind != "authenticator":
            raise ValueError("approver principal requires an authenticator ref")
        return self


class ApprovalRecord(ArtifactModel):
    authorization_ref: ArtifactRef
    status: ApprovalStatus
    approver_id: OpaqueId | None = None
    approver_role: str | None = None
    decided_at: UtcDateTime | None = None
    expires_at: UtcDateTime
    rationale_code: ReasonCode | None = None

    @model_validator(mode="after")
    def approved_record_requires_decision_metadata(self) -> ApprovalRecord:
        if self.status == ApprovalStatus.APPROVED and (
            self.approver_id is None
            or self.approver_role is None
            or self.decided_at is None
            or self.rationale_code is None
        ):
            raise ValueError("approved record requires approver, time, role, and rationale")
        if self.decided_at is not None and self.decided_at > self.expires_at:
            raise ValueError("approval cannot be decided after it expires")
        return self
