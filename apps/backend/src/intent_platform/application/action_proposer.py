from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import model_validator

from intent_platform.application.clarification_handoff import ClarificationHandoffMaterial
from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    ContractModel,
    ReasonCode,
    fingerprint_artifact_refs,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    ActionArguments,
    ActionProposal,
    IntentVerification,
    MarkOperatorRequiredArgs,
    RequestBonusArgs,
    RevisionFence,
    VerificationResult,
)
from intent_platform.domain.enums import (
    ActionName,
    IntentId,
    SemanticStatus,
    VerificationDecision,
)
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.inference import UnderstandingResult
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_proposal_supported,
    assert_understanding_budget,
    expected_idempotency_scope,
)
from intent_platform.domain.policies import ActionPolicy, ActionPolicyCatalog

# STORE_REPLY is deliberately absent: composing a reply is the run's own output,
# not an intent-owned business action, so it is proposed by the composer instead.
_INTENT_ACTIONS: dict[IntentId, ActionName] = {
    IntentId.BONUS_REQUEST: ActionName.REQUEST_BONUS,
    IntentId.TECHNICAL_ISSUE: ActionName.MARK_OPERATOR_REQUIRED,
    IntentId.HUMAN_OPERATOR: ActionName.MARK_OPERATOR_REQUIRED,
}

_BONUS_ELIGIBLE_REASON = "bonus.eligible_request_not_submitted"


class ProposalDisposition(StrEnum):
    PROPOSED = "proposed"
    NO_ACTION = "no_action"


class ProposedAction(ContractModel):
    """Either one fully supported proposal, or an explicit reason for none."""

    disposition: ProposalDisposition
    reason_code: ReasonCode
    verification: VerificationResult | None = None
    proposal: ActionProposal | None = None

    @model_validator(mode="after")
    def validate_proposed_action(self) -> ProposedAction:
        if self.disposition == ProposalDisposition.NO_ACTION:
            if self.verification is not None or self.proposal is not None:
                raise ValueError("a no-action decision cannot carry a proposal")
            return self
        if self.verification is None or self.proposal is None:
            raise ValueError("a proposal requires its own acting verification")
        if self.proposal.verification_ref != self.verification.to_ref():
            raise ValueError("proposal references another verification")
        return self


class ActionProposer:
    """Turn a read-only verification into at most one supported ActionProposal.

    The read-only verifier can never allow an action, which is exactly the point
    of ADR 0005. So proposing derives a separate *acting* verification: the
    read-only result answers "what is true", the acting one answers "may an
    action be proposed", and the derivation is an explicit artifact rather than a
    mutation of the original. The model is not consulted at any step here.
    """

    def __init__(self, *, catalog: ActionPolicyCatalog) -> None:
        self._catalog = catalog

    def propose(
        self,
        context: RunContext,
        verification: VerificationResult,
        evidence_items: tuple[EvidenceItem, ...],
        *,
        understanding: UnderstandingResult,
        now: datetime,
    ) -> ProposedAction:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("proposer clock must be timezone-aware")

        def no_action(reason_code: ReasonCode) -> ProposedAction:
            return ProposedAction(
                disposition=ProposalDisposition.NO_ACTION,
                reason_code=reason_code,
            )

        if verification.aggregate_decision != VerificationDecision.APPROVED:
            return no_action("verification_did_not_approve")

        try:
            assert_understanding_budget(context, understanding)
        except InvariantViolation:
            return no_action("understanding_model_input_mismatch")

        candidate = self._first_actionable(context, understanding, verification)
        if candidate is None:
            return no_action("no_intent_owns_a_granted_action")
        result, action, policy = candidate

        return self._build_supported_action(
            context,
            verification,
            evidence_items,
            result=result,
            action=action,
            policy=policy,
            now=now,
        )

    def propose_clarification_handoff(
        self,
        context: RunContext,
        material: ClarificationHandoffMaterial,
        *,
        now: datetime,
    ) -> ProposedAction:
        """Propose only the deterministic operator handoff proved by ``material``."""

        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("proposer clock must be timezone-aware")
        # Re-validate even when a caller manufactured a Pydantic instance with
        # ``model_construct``. This entrypoint accepts the exact typed proof,
        # never an arbitrary verification/evidence pair.
        exact = ClarificationHandoffMaterial.model_validate(
            material.model_dump(mode="python"),
            strict=True,
        )
        verification = exact.verification
        evidence = exact.evidence
        if (
            verification.meta.tenant_id != context.tenant_id
            or verification.meta.run_id != context.run_id
            or evidence.meta.tenant_id != context.tenant_id
            or evidence.meta.run_id != context.run_id
        ):
            raise ValueError("clarification handoff material is outside the run scope")
        result = verification.intent_results[0]
        action = ActionName.MARK_OPERATOR_REQUIRED
        policy = self._catalog.policy_for(action)
        if (
            policy is None
            or not policy.grants_action(
                tenant_id=context.tenant_id,
                intent_id=IntentId.HUMAN_OPERATOR,
            )
            or policy.action_ref not in context.dependency_lock.actions
        ):
            return ProposedAction(
                disposition=ProposalDisposition.NO_ACTION,
                reason_code="no_intent_owns_a_granted_action",
            )
        return self._build_supported_action(
            context,
            verification,
            (evidence,),
            result=result,
            action=action,
            policy=policy,
            now=now,
        )

    def _build_supported_action(
        self,
        context: RunContext,
        verification: VerificationResult,
        evidence_items: tuple[EvidenceItem, ...],
        *,
        result: IntentVerification,
        action: ActionName,
        policy: ActionPolicy,
        now: datetime,
    ) -> ProposedAction:
        arguments = _arguments_for(context, action, result)
        if arguments is None:
            return ProposedAction(
                disposition=ProposalDisposition.NO_ACTION,
                reason_code="action_arguments_cannot_be_derived",
            )

        acting = _acting_verification(verification, result, now=now)
        proposal = _build_proposal(
            context,
            acting,
            result,
            action=action,
            policy=policy,
            arguments=arguments,
            now=now,
        )
        acting_evidence_refs = evidence_refs_of(acting)
        supporting_evidence = tuple(
            item for item in evidence_items if item.to_ref() in acting_evidence_refs
        )
        try:
            assert_proposal_supported(
                context,
                acting,
                proposal,
                supporting_evidence,
                now,
            )
        except InvariantViolation:
            return ProposedAction(
                disposition=ProposalDisposition.NO_ACTION,
                reason_code="proposal_is_not_supported_by_evidence",
            )
        return ProposedAction(
            disposition=ProposalDisposition.PROPOSED,
            reason_code="intent_owns_a_granted_action",
            verification=acting,
            proposal=proposal,
        )

    def _first_actionable(
        self,
        context: RunContext,
        understanding: UnderstandingResult,
        verification: VerificationResult,
    ) -> tuple[IntentVerification, ActionName, ActionPolicy] | None:
        """Pick at most one action; the platform allows one per run, deterministically."""

        for result in verification.intent_results:
            if result.decision != VerificationDecision.APPROVED or not result.evidence_refs:
                continue
            action = _INTENT_ACTIONS.get(result.intent_id)
            if action is None:
                continue
            if not _understanding_owns_action(understanding, result.intent_id):
                continue
            if action == ActionName.REQUEST_BONUS and not _bonus_request_is_explicit_and_eligible(
                context,
                understanding,
                result,
            ):
                continue
            policy = self._catalog.policy_for(action)
            if policy is None:
                continue
            if not policy.grants_action(
                tenant_id=context.tenant_id,
                intent_id=result.intent_id,
            ):
                continue
            if policy.action_ref not in context.dependency_lock.actions:
                continue
            return result, action, policy
        return None


def _understanding_owns_action(
    understanding: UnderstandingResult,
    intent_id: IntentId,
) -> bool:
    if understanding.semantic_status != SemanticStatus.COMPLETE:
        return False
    return sum(intent.intent_id == intent_id for intent in understanding.intents) == 1


def _bonus_request_is_explicit_and_eligible(
    context: RunContext,
    understanding: UnderstandingResult,
    result: IntentVerification,
) -> bool:
    """Require both current-turn inference and exact authoritative eligibility.

    The inference is only a request gate. Evidence-backed verification remains
    the authority for eligibility, and neither history nor a status question can
    independently create a business action.
    """

    if (
        understanding.meta.tenant_id != context.tenant_id
        or understanding.meta.run_id != context.run_id
        or understanding.turn_fingerprint != context.turn_fingerprint
        or understanding.model_input_fingerprint != context.model_input_fingerprint
        or understanding.semantic_status != SemanticStatus.COMPLETE
        or result.reason_codes != (_BONUS_ELIGIBLE_REASON,)
    ):
        return False
    matches = tuple(
        intent
        for intent in understanding.intents
        if intent.intent_id == IntentId.BONUS_REQUEST
    )
    return (
        len(matches) == 1
        and matches[0].explicit_action_requested
        and not matches[0].missing_fields
    )


def _arguments_for(
    context: RunContext,
    action: ActionName,
    result: IntentVerification,
) -> ActionArguments | None:
    if action == ActionName.REQUEST_BONUS:
        return RequestBonusArgs(
            tenant_id=context.tenant_id,
            subject_id=context.subject_id,
        )
    if action == ActionName.MARK_OPERATOR_REQUIRED:
        return MarkOperatorRequiredArgs(
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            reason_code=result.reason_codes[0],
        )
    return None


def _acting_verification(
    verification: VerificationResult,
    acting_result: IntentVerification,
    *,
    now: datetime,
) -> VerificationResult:
    """Re-issue the verification with exactly one intent allowed to act."""

    meta = verification.meta
    intent_results = tuple(
        result.model_copy(
            update={
                "meta": ArtifactMeta(
                    artifact_id=_derived_id(
                        "intent-verification-acting",
                        meta,
                        result.intent_id.value,
                    ),
                    tenant_id=meta.tenant_id,
                    run_id=meta.run_id,
                    created_at=now,
                ),
                "action_allowed": result is acting_result,
            }
        )
        for result in verification.intent_results
    )
    evidence_refs = tuple(
        evidence_ref for result in intent_results for evidence_ref in result.evidence_refs
    )
    return VerificationResult(
        meta=ArtifactMeta(
            artifact_id=_derived_id(
                "verification-acting",
                meta,
                verification.canonical_fingerprint(),
            ),
            tenant_id=meta.tenant_id,
            run_id=meta.run_id,
            created_at=now,
        ),
        verifier_ref=verification.verifier_ref,
        policy_refs=verification.policy_refs,
        intent_results=intent_results,
        aggregate_decision=verification.aggregate_decision,
        evidence_bundle_fingerprint=fingerprint_artifact_refs(evidence_refs),
    )


def _build_proposal(
    context: RunContext,
    acting: VerificationResult,
    acting_result: IntentVerification,
    *,
    action: ActionName,
    policy: ActionPolicy,
    arguments: ActionArguments,
    now: datetime,
) -> ActionProposal:
    matching = next(
        result
        for result in acting.intent_results
        if result.intent_id == acting_result.intent_id
    )
    proposal_id = "proposal-" + fingerprint_text(
        "\x1f".join((context.tenant_id, context.run_id, action.value))
    )
    return ActionProposal(
        meta=ArtifactMeta(
            artifact_id=proposal_id,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=now,
        ),
        proposal_id=proposal_id,
        intent_id=acting_result.intent_id,
        action=action,
        action_ref=policy.action_ref,
        arguments=arguments,
        evidence_refs=matching.evidence_refs,
        verification_ref=acting.to_ref(),
        risk_level=policy.risk_level,
        revision_fence=RevisionFence(
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            expected_conversation_revision=context.conversation_revision,
            subject_id=context.subject_id,
            expected_subject_revision=context.subject_revision,
        ),
        idempotency_scope=expected_idempotency_scope(context, action),
        arguments_fingerprint=arguments.canonical_fingerprint(),
    )


def _derived_id(prefix: str, meta: ArtifactMeta, discriminator: str) -> str:
    return prefix + "-" + fingerprint_text(
        "\x1f".join((meta.tenant_id, meta.run_id, meta.artifact_id, discriminator))
    )


def evidence_refs_of(verification: VerificationResult) -> tuple[ArtifactRef, ...]:
    return tuple(
        evidence_ref
        for result in verification.intent_results
        for evidence_ref in result.evidence_refs
    )
