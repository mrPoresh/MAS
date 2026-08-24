from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from .base import (
    ArtifactModel,
    ArtifactRef,
    ContractModel,
    JsonScalar,
    OpaqueId,
    ReasonCode,
)
from .decisions import VerificationResult, aggregate_verification_decision
from .enums import EvidenceRevisionScope, IntentId, VerificationDecision
from .evidence import EvidenceItem


class AuthoritativeRevision(ContractModel):
    """One current repository revision used to reject stale read-only Evidence."""

    revision_scope: EvidenceRevisionScope
    resource_id: OpaqueId
    source_revision: Annotated[int, Field(ge=0)]


class EvidenceReadStatus(StrEnum):
    COMPLETE = "complete"
    NO_DATA = "no_data"
    UNKNOWN = "unknown"


class EvidenceReadCode(StrEnum):
    NO_ELIGIBLE_PROMOTIONS = "promotions.no_eligible_records"
    NO_PAYOUT = "payout.no_records"
    NO_DOCUMENTS = "document.no_records"
    NO_CONVERSATIONS = "conversation.no_records"
    PAYOUT_STATUS_UNKNOWN = "payout.status_unknown"
    DOCUMENT_STATUS_UNKNOWN = "document.status_unknown"


class EvidenceFactName(StrEnum):
    """Canonical Evidence facts shared by readers and deterministic verifiers."""

    ACCOUNT_COUNTRY = "account.country"
    ACCOUNT_ROLE_COUNT = "account.role_count"
    ACCOUNT_ROLE = "account.role"
    ACCOUNT_REVISION = "account.revision"
    ACCOUNT_TURNOVER = "account.turnover"
    ACCOUNT_TOTAL_DEPOSIT = "account.total_deposit"
    ACCOUNT_ACTIVE = "account.active"
    PROMOTION_ID = "promotion.id"
    PROMOTION_COUNTRY = "promotion.country"
    PROMOTION_LANGUAGE = "promotion.language"
    PROMOTION_NAME = "promotion.name"
    PROMOTION_DESCRIPTION = "promotion.description"
    PAYOUT_CATEGORY = "payout.category"
    PAYOUT_SAFE_REASON_CODE = "payout.safe_reason_code"
    PAYOUT_SAFE_REASON_MESSAGE = "payout.safe_reason_message"
    PAYOUT_AMOUNT_MINOR = "payout.amount_minor"
    PAYOUT_CURRENCY = "payout.currency"
    PAYOUT_REQUESTED_AT = "payout.requested_at"
    PAYOUT_UPDATED_AT = "payout.updated_at"
    DOCUMENT_TYPE = "document.type"
    DOCUMENT_CATEGORY = "document.category"
    DOCUMENT_SAFE_REASON_CODE = "document.safe_reason_code"
    DOCUMENT_SAFE_REASON_MESSAGE = "document.safe_reason_message"
    DOCUMENT_SUBMITTED_AT = "document.submitted_at"
    DOCUMENT_UPDATED_AT = "document.updated_at"
    CONVERSATION_ID = "conversation.id"
    CONVERSATION_REVISION = "conversation.revision"
    CONVERSATION_PREFERRED_LANGUAGE = "conversation.preferred_language"
    CONVERSATION_REQUIRES_OPERATOR = "conversation.requires_operator"
    CONVERSATION_LAST_MESSAGE_SEQUENCE = "conversation.last_message_sequence"
    CONVERSATION_MESSAGE_COUNT = "conversation.message_count"
    MESSAGE_SEQUENCE = "conversation.message.sequence"
    MESSAGE_DIRECTION = "conversation.message.direction"
    MESSAGE_LANGUAGE = "conversation.message.language"
    MESSAGE_TEXT = "conversation.message.text"
    MESSAGE_CREATED_AT = "conversation.message.created_at"


def evidence_fact_values(
    item: EvidenceItem,
    name: EvidenceFactName,
) -> tuple[JsonScalar, ...]:
    """Return ordered normalized values for one canonical fact name."""

    return tuple(fact.normalized_value for fact in item.facts if fact.name == name.value)


class EvidenceReadOutcome(ContractModel):
    """Typed authoritative read result without fake Evidence for missing data."""

    tenant_id: OpaqueId
    run_id: OpaqueId
    intent_id: IntentId
    purpose: Annotated[str, StringConstraints(min_length=1, max_length=240)]
    status: EvidenceReadStatus
    items: tuple[EvidenceItem, ...] = ()
    code: EvidenceReadCode | None = None
    authoritative_revisions: tuple[AuthoritativeRevision, ...] = ()

    @model_validator(mode="after")
    def validate_result_shape(self) -> EvidenceReadOutcome:
        if self.status == EvidenceReadStatus.COMPLETE:
            if not self.items or self.code is not None:
                raise ValueError("complete Evidence read requires items and no code")
        elif self.status == EvidenceReadStatus.NO_DATA:
            if self.items or self.code is None:
                raise ValueError("no-data Evidence read requires a code and no fake items")
        elif not self.items or self.code not in {
            EvidenceReadCode.PAYOUT_STATUS_UNKNOWN,
            EvidenceReadCode.DOCUMENT_STATUS_UNKNOWN,
        }:
            raise ValueError("unknown Evidence read requires safe items and an unknown code")

        for item in self.items:
            if item.meta.tenant_id != self.tenant_id or item.meta.run_id != self.run_id:
                raise ValueError("Evidence item is outside the read outcome scope")
            if item.intent_id != self.intent_id or item.purpose != self.purpose:
                raise ValueError("Evidence item is outside the read purpose or intent")

        expected_revisions = tuple(
            AuthoritativeRevision(
                revision_scope=item.revision_scope,
                resource_id=item.resource_id,
                source_revision=item.source_revision,
            )
            for item in self.items
        )
        if self.authoritative_revisions != expected_revisions:
            raise ValueError(
                "read outcome revisions must exactly match Evidence item order"
            )
        return self


class AuthoritativeVersionMap(ContractModel):
    """Tenant/run-scoped revision fence supplied by authoritative repositories."""

    tenant_id: OpaqueId
    run_id: OpaqueId
    revisions: tuple[AuthoritativeRevision, ...] = ()

    @model_validator(mode="after")
    def reject_duplicate_resources(self) -> AuthoritativeVersionMap:
        keys = tuple((revision.revision_scope, revision.resource_id) for revision in self.revisions)
        if len(keys) != len(set(keys)):
            raise ValueError("authoritative version map cannot repeat a resource")
        return self

    def revision_for(
        self,
        revision_scope: EvidenceRevisionScope,
        resource_id: str,
    ) -> int | None:
        match = next(
            (
                revision.source_revision
                for revision in self.revisions
                if revision.revision_scope == revision_scope and revision.resource_id == resource_id
            ),
            None,
        )
        return match


class ResponseIntentPart(ArtifactModel):
    """One isolated, deterministic user-facing result for one understood intent."""

    intent_id: IntentId
    decision: VerificationDecision
    reason_codes: Annotated[tuple[ReasonCode, ...], Field(min_length=1)]
    evidence_refs: tuple[ArtifactRef, ...] = ()
    text: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=6_000),
    ]
    action_executed: Literal[False] = False

    @model_validator(mode="after")
    def validate_evidence_scope(self) -> ResponseIntentPart:
        keys = tuple(
            (
                evidence_ref.tenant_id,
                evidence_ref.run_id,
                evidence_ref.artifact_kind,
                evidence_ref.artifact_id,
                evidence_ref.fingerprint,
            )
            for evidence_ref in self.evidence_refs
        )
        if len(keys) != len(set(keys)):
            raise ValueError("response intent part cannot repeat Evidence references")
        if any(
            evidence_ref.tenant_id != self.meta.tenant_id or evidence_ref.run_id != self.meta.run_id
            for evidence_ref in self.evidence_refs
        ):
            raise ValueError("response Evidence is outside the response part scope")
        return self


class CombinedReadOnlyResponse(ArtifactModel):
    """Stable fan-in of per-intent answers; it never records an executed action."""

    verification_ref: ArtifactRef
    language: Annotated[
        str,
        StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$"),
    ]
    intent_parts: Annotated[
        tuple[ResponseIntentPart, ...],
        Field(min_length=1, max_length=3),
    ]
    aggregate_decision: VerificationDecision
    partial: bool
    clarification_required: bool
    handoff_required: bool
    text: Annotated[str, StringConstraints(min_length=1, max_length=8_000)]

    @model_validator(mode="after")
    def validate_combination(self) -> CombinedReadOnlyResponse:
        intent_ids = tuple(part.intent_id for part in self.intent_parts)
        if len(intent_ids) != len(set(intent_ids)):
            raise ValueError("combined response cannot repeat an intent")
        if any(
            part.meta.tenant_id != self.meta.tenant_id or part.meta.run_id != self.meta.run_id
            for part in self.intent_parts
        ):
            raise ValueError("response part is outside the combined response scope")
        evidence_refs = tuple(
            evidence_ref for part in self.intent_parts for evidence_ref in part.evidence_refs
        )
        evidence_keys = tuple(
            (
                evidence_ref.tenant_id,
                evidence_ref.run_id,
                evidence_ref.artifact_kind,
                evidence_ref.artifact_id,
                evidence_ref.fingerprint,
            )
            for evidence_ref in evidence_refs
        )
        if len(evidence_keys) != len(set(evidence_keys)):
            raise ValueError("combined response cannot share Evidence between intents")
        decisions = tuple(part.decision for part in self.intent_parts)
        if self.aggregate_decision != aggregate_verification_decision(decisions):
            raise ValueError("combined response aggregate decision is inconsistent")
        expected_partial = any(
            decision
            in {
                VerificationDecision.NEEDS_CONTEXT,
                VerificationDecision.NEEDS_CLARIFICATION,
                VerificationDecision.REJECTED,
            }
            for decision in decisions
        )
        if self.partial != expected_partial:
            raise ValueError("combined response partial flag is inconsistent")
        if self.clarification_required != (VerificationDecision.NEEDS_CLARIFICATION in decisions):
            raise ValueError("combined response clarification flag is inconsistent")
        operator_handoff_approved = any(
            part.intent_id in {IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR}
            and part.decision == VerificationDecision.APPROVED
            for part in self.intent_parts
        )
        if self.handoff_required != (
            VerificationDecision.HANDOFF in decisions or operator_handoff_approved
        ):
            raise ValueError("combined response handoff flag is inconsistent")
        if self.text != "\n\n".join(part.text for part in self.intent_parts):
            raise ValueError("combined response text must preserve stable intent order")
        return self


class ReadOnlyRunOutcome(ContractModel):
    """Exact verification/response pair returned by the read-only runtime."""

    verification: VerificationResult
    response: CombinedReadOnlyResponse

    @model_validator(mode="after")
    def validate_exact_verification_link(self) -> ReadOnlyRunOutcome:
        if self.response.verification_ref != self.verification.to_ref():
            raise ValueError("read-only response references another verification")
        if (
            self.response.meta.tenant_id != self.verification.meta.tenant_id
            or self.response.meta.run_id != self.verification.meta.run_id
        ):
            raise ValueError("read-only response and verification scopes differ")
        if self.response.aggregate_decision != self.verification.aggregate_decision:
            raise ValueError("response and verification aggregate decisions differ")
        response_shape = tuple(
            (
                part.intent_id,
                part.decision,
                part.reason_codes,
                part.evidence_refs,
            )
            for part in self.response.intent_parts
        )
        verification_shape = tuple(
            (
                result.intent_id,
                result.decision,
                result.reason_codes,
                result.evidence_refs,
            )
            for result in self.verification.intent_results
        )
        if response_shape != verification_shape:
            raise ValueError("response parts do not exactly match per-intent verification")
        if any(result.action_allowed for result in self.verification.intent_results):
            raise ValueError("read-only outcome cannot allow an action")
        return self
