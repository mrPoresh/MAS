from __future__ import annotations

import unittest
from datetime import timedelta
from typing import NamedTuple

from pydantic import ValidationError

from intent_platform.domain.base import (
    TenantScope,
    fingerprint_artifact_refs,
    fingerprint_text,
)
from intent_platform.domain.decisions import (
    ActionProposal,
    ApprovalRecord,
    ApproverPrincipal,
    AuthorizationRecord,
    IntentVerification,
    RequestBonusArgs,
    RevisionFence,
    VerificationResult,
)
from intent_platform.domain.context import ActionBindingLock
from intent_platform.domain.enums import (
    ActionName,
    ApprovalStatus,
    AuthorizationDecision,
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
    ReceiptStatus,
    RiskLevel,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.evidence import EvidenceFact, EvidenceItem
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_command_chain,
    assert_checkpoint_transition,
    assert_execution_ready,
    expected_idempotency_key,
    expected_idempotency_scope,
    assert_proposal_supported,
    assert_receipt_chain,
    assert_success_response_allowed,
)
from intent_platform.domain.run import RunCheckpoint
from intent_platform.domain.run import RunUsage
from tests.unit.factories import (
    ACTION,
    ACTION_BINDING,
    ACTION_BINDING_LOCK,
    AUTHENTICATOR,
    EXECUTOR,
    NOW,
    POLICY,
    TOOL,
    VERIFIER,
    context,
    meta,
    ref,
)


class Chain(NamedTuple):
    evidence: EvidenceItem
    verification: VerificationResult
    proposal: ActionProposal
    authorization: AuthorizationRecord
    command: ActionCommand


def chain() -> Chain:
    ctx = context()
    evidence_fact = EvidenceFact(
        meta=meta("role-fact"),
        name="role",
        raw_value="player",
        normalized_value="player",
    )
    evidence = EvidenceItem(
        meta=meta("evidence"),
        evidence_id="evidence-1",
        intent_id=IntentId.BONUS_REQUEST,
        subject_id=ctx.subject_id,
        purpose="verify loyalty bonus roles",
        source_ref=TOOL,
        revision_scope=EvidenceRevisionScope.SUBJECT,
        resource_id=ctx.subject_id,
        source_revision=ctx.subject_revision,
        observed_at=NOW,
        fresh_until=NOW + timedelta(seconds=30),
        authority=EvidenceAuthority.AUTHORITATIVE,
        classification="account.roles",
        facts=(evidence_fact,),
    )
    intent_verification = IntentVerification(
        meta=meta("intent-verification"),
        intent_id=IntentId.BONUS_REQUEST,
        decision=VerificationDecision.APPROVED,
        reason_codes=("eligible",),
        evidence_refs=(evidence.to_ref(),),
        action_allowed=True,
    )
    verification = VerificationResult(
        meta=meta("verification"),
        verifier_ref=VERIFIER,
        policy_refs=(POLICY,),
        intent_results=(intent_verification,),
        aggregate_decision=VerificationDecision.APPROVED,
        evidence_bundle_fingerprint=fingerprint_artifact_refs((evidence.to_ref(),)),
    )
    arguments = RequestBonusArgs(tenant_id=ctx.tenant_id, subject_id=ctx.subject_id)
    fence = RevisionFence(
        tenant_id=ctx.tenant_id,
        conversation_id=ctx.conversation_id,
        expected_conversation_revision=ctx.conversation_revision,
        subject_id=ctx.subject_id,
        expected_subject_revision=ctx.subject_revision,
    )
    proposal = ActionProposal(
        meta=meta("proposal"),
        proposal_id="proposal-1",
        intent_id=IntentId.BONUS_REQUEST,
        action=ActionName.REQUEST_BONUS,
        action_ref=ACTION,
        arguments=arguments,
        evidence_refs=(evidence.to_ref(),),
        verification_ref=verification.to_ref(),
        risk_level=RiskLevel.MEDIUM,
        revision_fence=fence,
        idempotency_scope=expected_idempotency_scope(
            ctx,
            ActionName.REQUEST_BONUS,
        ),
        arguments_fingerprint=arguments.canonical_fingerprint(),
    )
    authorization = AuthorizationRecord(
        meta=meta("authorization"),
        authorization_id="authorization-1",
        proposal_ref=proposal.to_ref(),
        proposal_fingerprint=proposal.canonical_fingerprint(),
        decision=AuthorizationDecision.ALLOWED,
        policy_refs=(POLICY,),
        checked_scope=TenantScope(tenant_id=ctx.tenant_id),
        checked_subject_id=ctx.subject_id,
        checked_revision_fence=fence,
        risk_level=RiskLevel.MEDIUM,
        reason_codes=("sandbox_auto_authorized",),
        valid_until=NOW + timedelta(seconds=30),
        emergency_deny_epoch=2,
    )
    command = ActionCommand(
        meta=meta("command"),
        command_id="command-1",
        action=proposal.action,
        action_ref=proposal.action_ref,
        arguments=proposal.arguments,
        proposal_ref=proposal.to_ref(),
        authorization_ref=authorization.to_ref(),
        action_binding_ref=ACTION_BINDING,
        revision_fence=fence,
        idempotency_key=expected_idempotency_key(ctx, proposal),
        deadline_at=NOW + timedelta(seconds=20),
        dependency_fingerprint=ctx.dependency_lock.canonical_fingerprint(),
    )
    return Chain(evidence, verification, proposal, authorization, command)


def receipt_for(
    command: ActionCommand,
    *,
    status: ReceiptStatus,
    after_revision: int,
    tenant_id: str = "tenant-a",
    idempotency_key: str | None = None,
) -> ExecutionReceipt:
    return ExecutionReceipt(
        meta=meta("receipt", tenant_id=tenant_id),
        receipt_id="receipt-1",
        command_ref=command.to_ref(),
        executor_ref=EXECUTOR,
        action_binding_ref=command.action_binding_ref,
        idempotency_key=idempotency_key or command.idempotency_key,
        status=status,
        before_subject_revision=7,
        after_subject_revision=after_revision,
        before_conversation_revision=4,
        after_conversation_revision=4,
        result_code="result",
        reconciliation_required=status == ReceiptStatus.AMBIGUOUS,
    )


def relink_evidence(
    item: Chain,
    evidence: EvidenceItem,
) -> tuple[VerificationResult, ActionProposal]:
    intent_result = item.verification.intent_results[0].model_copy(
        update={"evidence_refs": (evidence.to_ref(),)}
    )
    verification = item.verification.model_copy(
        update={
            "intent_results": (intent_result,),
            "evidence_bundle_fingerprint": fingerprint_artifact_refs(
                (evidence.to_ref(),)
            ),
        }
    )
    proposal = item.proposal.model_copy(
        update={
            "evidence_refs": (evidence.to_ref(),),
            "verification_ref": verification.to_ref(),
        }
    )
    return verification, proposal


def owner_principal() -> ApproverPrincipal:
    return ApproverPrincipal(
        tenant_id="tenant-a",
        principal_id="owner-1",
        roles=("owner",),
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=NOW - timedelta(seconds=1),
    )


class ExecutionInvariantTests(unittest.TestCase):
    def test_authorized_chain_is_accepted(self) -> None:
        item = chain()
        assert_command_chain(
            context(),
            item.verification,
            item.proposal,
            item.authorization,
            item.command,
            (item.evidence,),
            NOW,
        )

    def test_verification_rejects_wrong_bundle_fingerprint(self) -> None:
        item = chain()
        with self.assertRaises(ValidationError):
            VerificationResult(
                meta=item.verification.meta,
                verifier_ref=item.verification.verifier_ref,
                policy_refs=item.verification.policy_refs,
                intent_results=item.verification.intent_results,
                aggregate_decision=item.verification.aggregate_decision,
                evidence_bundle_fingerprint=fingerprint_text("forged-bundle"),
            )

    def test_aggregate_cannot_hide_a_handoff_intent(self) -> None:
        item = chain()
        handoff = IntentVerification(
            meta=meta("handoff-verification"),
            intent_id=IntentId.PAYOUT_STATUS,
            decision=VerificationDecision.HANDOFF,
            reason_codes=("operator_required",),
        )
        forged = item.verification.model_copy(
            update={
                "intent_results": item.verification.intent_results + (handoff,),
                "aggregate_decision": VerificationDecision.APPROVED,
            }
        )
        proposal = item.proposal.model_copy(
            update={"verification_ref": forged.to_ref()}
        )
        with self.assertRaises(InvariantViolation):
            assert_proposal_supported(
                context(),
                forged,
                proposal,
                (item.evidence,),
                NOW,
            )

    def test_evidence_intent_must_match_verified_intent(self) -> None:
        item = chain()
        wrong_intent = item.evidence.model_copy(
            update={"intent_id": IntentId.PROMOTIONS}
        )
        verification, proposal = relink_evidence(item, wrong_intent)
        with self.assertRaises(InvariantViolation):
            assert_proposal_supported(
                context(),
                verification,
                proposal,
                (wrong_intent,),
                NOW,
            )

    def test_action_evidence_requires_ttl_and_current_revision(self) -> None:
        item = chain()
        without_ttl = item.evidence.model_copy(update={"fresh_until": None})
        verification, proposal = relink_evidence(item, without_ttl)
        with self.assertRaises(InvariantViolation):
            assert_proposal_supported(
                context(),
                verification,
                proposal,
                (without_ttl,),
                NOW,
            )
        stale = item.evidence.model_copy(update={"source_revision": 6})
        verification, proposal = relink_evidence(item, stale)
        with self.assertRaises(InvariantViolation):
            assert_proposal_supported(
                context(),
                verification,
                proposal,
                (stale,),
                NOW,
            )

    def test_verifier_must_be_pinned(self) -> None:
        item = chain()
        unpinned = item.verification.model_copy(
            update={"verifier_ref": ref("verifier", "unpublished")}
        )
        proposal = item.proposal.model_copy(
            update={"verification_ref": unpinned.to_ref()}
        )
        with self.assertRaises(InvariantViolation):
            assert_proposal_supported(
                context(),
                unpinned,
                proposal,
                (item.evidence,),
                NOW,
            )

    def test_denied_authorization_cannot_create_command(self) -> None:
        item = chain()
        denied = item.authorization.model_copy(
            update={"decision": AuthorizationDecision.DENIED}
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                item.proposal,
                denied,
                item.command,
                (item.evidence,),
                NOW,
            )

    def test_action_arguments_cannot_cross_tenant(self) -> None:
        item = chain()
        unsafe_args = RequestBonusArgs(tenant_id="tenant-b", subject_id="user-1")
        with self.assertRaises(ValidationError):
            ActionProposal(
                meta=item.proposal.meta,
                proposal_id=item.proposal.proposal_id,
                intent_id=item.proposal.intent_id,
                action=item.proposal.action,
                action_ref=item.proposal.action_ref,
                arguments=unsafe_args,
                evidence_refs=item.proposal.evidence_refs,
                verification_ref=item.proposal.verification_ref,
                risk_level=item.proposal.risk_level,
                revision_fence=item.proposal.revision_fence,
                idempotency_scope=item.proposal.idempotency_scope,
                arguments_fingerprint=unsafe_args.canonical_fingerprint(),
            )

    def test_unverified_evidence_cannot_support_action(self) -> None:
        item = chain()
        forged = item.proposal.model_copy(
            update={"evidence_refs": (item.verification.to_ref(),)}
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                forged,
                item.authorization,
                item.command,
                (item.evidence,),
                NOW,
            )

    def test_wrong_intent_cannot_request_bonus(self) -> None:
        item = chain()
        forged = item.proposal.model_copy(update={"intent_id": IntentId.PROMOTIONS})
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                forged,
                item.authorization,
                item.command,
                (item.evidence,),
                NOW,
            )

    def test_handoff_aggregate_cannot_produce_action(self) -> None:
        item = chain()
        handoff = item.verification.model_copy(
            update={"aggregate_decision": VerificationDecision.HANDOFF}
        )
        proposal = item.proposal.model_copy(
            update={"verification_ref": handoff.to_ref()}
        )
        with self.assertRaises(InvariantViolation):
            assert_proposal_supported(
                context(),
                handoff,
                proposal,
                (item.evidence,),
                NOW,
            )

    def test_command_dependencies_must_match_pinned_lock(self) -> None:
        item = chain()
        tampered = item.command.model_copy(
            update={"dependency_fingerprint": fingerprint_text("tampered")}
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                item.proposal,
                item.authorization,
                tampered,
                (item.evidence,),
                NOW,
            )

    def test_command_action_binding_must_be_pinned(self) -> None:
        item = chain()
        tampered = item.command.model_copy(
            update={"action_binding_ref": ref("action-binding", "unpublished")}
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                item.proposal,
                item.authorization,
                tampered,
                (item.evidence,),
                NOW,
            )

    def test_pinned_binding_cannot_be_crossed_with_another_action(self) -> None:
        item = chain()
        other_action = ref("action", "mark-operator")
        other_binding_ref = ref("action-binding", "local-mark-operator")
        other_binding = ActionBindingLock(
            action=ActionName.MARK_OPERATOR_REQUIRED,
            action_ref=other_action,
            binding_ref=other_binding_ref,
            executor_ref=EXECUTOR,
        )
        base_context = context()
        crossed_lock = base_context.dependency_lock.model_copy(
            update={
                "actions": base_context.dependency_lock.actions + (other_action,),
                "action_bindings": (ACTION_BINDING_LOCK, other_binding),
            }
        )
        crossed_context = base_context.model_copy(
            update={"dependency_lock": crossed_lock}
        )
        tampered = item.command.model_copy(
            update={
                "action_binding_ref": other_binding_ref,
                "dependency_fingerprint": crossed_lock.canonical_fingerprint(),
            }
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                crossed_context,
                item.verification,
                item.proposal,
                item.authorization,
                tampered,
                (item.evidence,),
                NOW,
            )

    def test_command_requires_the_exact_deterministic_idempotency_key(self) -> None:
        item = chain()
        tampered = item.command.model_copy(
            update={"idempotency_key": fingerprint_text("alternate-retry-key")}
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                item.proposal,
                item.authorization,
                tampered,
                (item.evidence,),
                NOW,
            )

    def test_proposal_cannot_mint_a_second_scope_for_the_same_turn_action(self) -> None:
        item = chain()
        alternate_scope = item.proposal.model_copy(
            update={"idempotency_scope": fingerprint_text("alternate-scope")}
        )
        with self.assertRaises(InvariantViolation):
            assert_proposal_supported(
                context(),
                item.verification,
                alternate_scope,
                (item.evidence,),
                NOW,
            )

    def test_risk_cannot_be_downgraded(self) -> None:
        item = chain()
        high_risk = item.proposal.model_copy(update={"risk_level": RiskLevel.HIGH})
        downgraded = item.authorization.model_copy(
            update={
                "proposal_ref": high_risk.to_ref(),
                "proposal_fingerprint": high_risk.canonical_fingerprint(),
            }
        )
        command = item.command.model_copy(
            update={
                "proposal_ref": high_risk.to_ref(),
                "authorization_ref": downgraded.to_ref(),
            }
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                high_risk,
                downgraded,
                command,
                (item.evidence,),
                NOW,
            )

    def test_high_risk_chain_requires_matching_human_approval(self) -> None:
        item = chain()
        proposal = item.proposal.model_copy(update={"risk_level": RiskLevel.HIGH})
        authorization = item.authorization.model_copy(
            update={
                "proposal_ref": proposal.to_ref(),
                "proposal_fingerprint": proposal.canonical_fingerprint(),
                "risk_level": RiskLevel.HIGH,
            }
        )
        command = item.command.model_copy(
            update={
                "proposal_ref": proposal.to_ref(),
                "authorization_ref": authorization.to_ref(),
            }
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                proposal,
                authorization,
                command,
                (item.evidence,),
                NOW,
            )
        approval = ApprovalRecord(
            meta=meta("approval"),
            authorization_ref=authorization.to_ref(),
            status=ApprovalStatus.APPROVED,
            approver_id="owner-1",
            approver_role="owner",
            decided_at=NOW,
            expires_at=NOW + timedelta(seconds=30),
            rationale_code="reviewed",
        )
        assert_command_chain(
            context(),
            item.verification,
            proposal,
            authorization,
            command,
            (item.evidence,),
            NOW,
            approval,
            owner_principal(),
        )
        attacker_approval = approval.model_copy(
            update={"approver_id": "attacker-1", "approver_role": "attacker"}
        )
        attacker_principal = ApproverPrincipal(
            tenant_id="tenant-a",
            principal_id="attacker-1",
            roles=("attacker",),
            authenticator_ref=AUTHENTICATOR,
            authenticated_at=NOW - timedelta(seconds=1),
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                proposal,
                authorization,
                command,
                (item.evidence,),
                NOW,
                attacker_approval,
                attacker_principal,
            )

    def test_future_human_approval_is_rejected(self) -> None:
        item = chain()
        proposal = item.proposal.model_copy(update={"risk_level": RiskLevel.HIGH})
        authorization = item.authorization.model_copy(
            update={
                "proposal_ref": proposal.to_ref(),
                "proposal_fingerprint": proposal.canonical_fingerprint(),
                "risk_level": RiskLevel.HIGH,
            }
        )
        command = item.command.model_copy(
            update={
                "proposal_ref": proposal.to_ref(),
                "authorization_ref": authorization.to_ref(),
            }
        )
        future_approval = ApprovalRecord(
            meta=meta("future-approval"),
            authorization_ref=authorization.to_ref(),
            status=ApprovalStatus.APPROVED,
            approver_id="owner-1",
            approver_role="owner",
            decided_at=NOW + timedelta(seconds=5),
            expires_at=NOW + timedelta(seconds=30),
            rationale_code="reviewed",
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                proposal,
                authorization,
                command,
                (item.evidence,),
                NOW,
                future_approval,
                owner_principal(),
            )

    def test_prohibited_action_is_never_authorized(self) -> None:
        item = chain()
        prohibited = item.proposal.model_copy(update={"risk_level": RiskLevel.PROHIBITED})
        authorization = item.authorization.model_copy(
            update={
                "proposal_ref": prohibited.to_ref(),
                "proposal_fingerprint": prohibited.canonical_fingerprint(),
                "risk_level": RiskLevel.PROHIBITED,
            }
        )
        command = item.command.model_copy(
            update={
                "proposal_ref": prohibited.to_ref(),
                "authorization_ref": authorization.to_ref(),
            }
        )
        with self.assertRaises(InvariantViolation):
            assert_command_chain(
                context(),
                item.verification,
                prohibited,
                authorization,
                command,
                (item.evidence,),
                NOW,
            )

    def test_stale_conversation_revision_blocks_execution(self) -> None:
        item = chain()
        with self.assertRaises(InvariantViolation):
            assert_execution_ready(
                context(),
                item.verification,
                item.proposal,
                item.authorization,
                item.command,
                (item.evidence,),
                NOW,
                current_conversation_revision=5,
                current_subject_revision=7,
                current_emergency_deny_epoch=2,
            )

    def test_emergency_epoch_change_blocks_execution(self) -> None:
        item = chain()
        with self.assertRaises(InvariantViolation):
            assert_execution_ready(
                context(),
                item.verification,
                item.proposal,
                item.authorization,
                item.command,
                (item.evidence,),
                NOW,
                current_conversation_revision=4,
                current_subject_revision=7,
                current_emergency_deny_epoch=3,
            )

    def test_receipt_must_match_tenant_and_idempotency_key(self) -> None:
        item = chain()
        wrong_tenant = receipt_for(
            item.command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
            tenant_id="tenant-b",
        )
        with self.assertRaises(InvariantViolation):
            assert_receipt_chain(context(), item.command, wrong_tenant)
        wrong_key = receipt_for(
            item.command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
            idempotency_key="tenant-a:other-command",
        )
        with self.assertRaises(InvariantViolation):
            assert_receipt_chain(context(), item.command, wrong_key)

    def test_receipt_executor_and_conversation_revision_are_attested(self) -> None:
        item = chain()
        wrong_executor = receipt_for(
            item.command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
        ).model_copy(update={"executor_ref": ref("executor", "unpublished")})
        with self.assertRaises(InvariantViolation):
            assert_receipt_chain(context(), item.command, wrong_executor)
        wrong_conversation_delta = receipt_for(
            item.command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
        ).model_copy(update={"after_conversation_revision": 5})
        with self.assertRaises(InvariantViolation):
            assert_receipt_chain(
                context(),
                item.command,
                wrong_conversation_delta,
            )

    def test_failed_receipt_cannot_hide_a_partial_mutation(self) -> None:
        item = chain()
        failed = receipt_for(
            item.command,
            status=ReceiptStatus.FAILED,
            after_revision=7,
        )
        forged = failed.model_copy(update={"after_subject_revision": 8})
        with self.assertRaises(InvariantViolation):
            assert_receipt_chain(context(), item.command, forged)

    def test_success_response_requires_completed_matching_receipt(self) -> None:
        item = chain()
        ambiguous = receipt_for(
            item.command,
            status=ReceiptStatus.AMBIGUOUS,
            after_revision=7,
        )
        with self.assertRaises(InvariantViolation):
            assert_success_response_allowed(
                context(),
                item.verification,
                item.proposal,
                item.authorization,
                item.command,
                (item.evidence,),
                ambiguous,
                NOW,
                current_conversation_revision=4,
                current_subject_revision=7,
                current_emergency_deny_epoch=2,
            )
        completed = receipt_for(
            item.command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
        )
        assert_success_response_allowed(
            context(),
            item.verification,
            item.proposal,
            item.authorization,
            item.command,
            (item.evidence,),
            completed,
            NOW,
            current_conversation_revision=4,
            current_subject_revision=7,
            current_emergency_deny_epoch=2,
        )

    def test_success_response_revalidates_the_full_execution_chain(self) -> None:
        item = chain()
        forged_command = item.command.model_copy(
            update={"proposal_ref": item.verification.to_ref()}
        )
        forged_receipt = receipt_for(
            forged_command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
        )
        with self.assertRaises(InvariantViolation):
            assert_success_response_allowed(
                context(),
                item.verification,
                item.proposal,
                item.authorization,
                forged_command,
                (item.evidence,),
                forged_receipt,
                NOW,
                current_conversation_revision=4,
                current_subject_revision=7,
                current_emergency_deny_epoch=2,
            )

    def test_completed_checkpoint_receipt_must_use_recorded_command(self) -> None:
        item = chain()
        previous = RunCheckpoint(
            meta=meta("checkpoint-executing"),
            status=RunStatus.EXECUTING,
            run_revision=8,
            verification_ref=item.verification.to_ref(),
            proposal_ref=item.proposal.to_ref(),
            authorization_ref=item.authorization.to_ref(),
            command_ref=item.command.to_ref(),
        )
        other_command = item.command.model_copy(update={"command_id": "command-2"})
        other_receipt = receipt_for(
            other_command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
        )
        target = RunCheckpoint(
            meta=meta("checkpoint-completed"),
            status=RunStatus.COMPLETED,
            run_revision=9,
            verification_ref=previous.verification_ref,
            proposal_ref=previous.proposal_ref,
            authorization_ref=previous.authorization_ref,
            command_ref=previous.command_ref,
            receipt_refs=(other_receipt.to_ref(),),
            terminal_reason="success",
        )
        with self.assertRaises(InvariantViolation):
            assert_checkpoint_transition(
                context(),
                previous,
                target,
                command=other_command,
                receipt=other_receipt,
            )

    def test_completed_checkpoint_cannot_claim_an_unrecorded_receipt(self) -> None:
        item = chain()
        ambiguous = receipt_for(
            item.command,
            status=ReceiptStatus.AMBIGUOUS,
            after_revision=7,
        )
        completed = receipt_for(
            item.command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
        )
        previous = RunCheckpoint(
            meta=meta("checkpoint-executing-with-receipt"),
            status=RunStatus.EXECUTING,
            run_revision=8,
            verification_ref=item.verification.to_ref(),
            proposal_ref=item.proposal.to_ref(),
            authorization_ref=item.authorization.to_ref(),
            command_ref=item.command.to_ref(),
            receipt_refs=(ambiguous.to_ref(),),
        )
        target = RunCheckpoint(
            meta=meta("checkpoint-completed-with-receipt"),
            status=RunStatus.COMPLETED,
            run_revision=9,
            verification_ref=previous.verification_ref,
            proposal_ref=previous.proposal_ref,
            authorization_ref=previous.authorization_ref,
            command_ref=previous.command_ref,
            receipt_refs=previous.receipt_refs,
            terminal_reason="success",
        )
        with self.assertRaises(InvariantViolation):
            assert_checkpoint_transition(
                context(),
                previous,
                target,
                command=item.command,
                receipt=completed,
            )

    def test_checkpoint_receipt_history_cannot_be_reordered(self) -> None:
        item = chain()
        ambiguous = receipt_for(
            item.command,
            status=ReceiptStatus.AMBIGUOUS,
            after_revision=7,
        )
        completed = receipt_for(
            item.command,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
        )
        previous = RunCheckpoint(
            meta=meta("checkpoint-reconciling"),
            status=RunStatus.RECONCILING,
            run_revision=9,
            verification_ref=item.verification.to_ref(),
            proposal_ref=item.proposal.to_ref(),
            authorization_ref=item.authorization.to_ref(),
            command_ref=item.command.to_ref(),
            receipt_refs=(ambiguous.to_ref(), completed.to_ref()),
        )
        target = RunCheckpoint(
            meta=meta("checkpoint-failed"),
            status=RunStatus.FAILED,
            run_revision=10,
            verification_ref=previous.verification_ref,
            proposal_ref=previous.proposal_ref,
            authorization_ref=previous.authorization_ref,
            command_ref=previous.command_ref,
            receipt_refs=tuple(reversed(previous.receipt_refs)),
            terminal_reason="reconciliation_failed",
        )
        with self.assertRaises(InvariantViolation):
            assert_checkpoint_transition(context(), previous, target)

    def test_authorized_checkpoint_requires_an_allowed_authorization_artifact(self) -> None:
        item = chain()
        previous = RunCheckpoint(
            meta=meta("checkpoint-proposed"),
            status=RunStatus.PROPOSED,
            run_revision=5,
            verification_ref=item.verification.to_ref(),
            proposal_ref=item.proposal.to_ref(),
        )
        denied = item.authorization.model_copy(
            update={"decision": AuthorizationDecision.DENIED}
        )
        target = RunCheckpoint(
            meta=meta("checkpoint-authorized"),
            status=RunStatus.AUTHORIZED,
            run_revision=6,
            verification_ref=previous.verification_ref,
            proposal_ref=previous.proposal_ref,
            authorization_ref=denied.to_ref(),
        )
        with self.assertRaises(InvariantViolation):
            assert_checkpoint_transition(
                context(),
                previous,
                target,
                verification=item.verification,
                proposal=item.proposal,
                authorization=denied,
                evidence_items=(item.evidence,),
                now=NOW,
            )

    def test_command_ready_checkpoint_revalidates_the_full_chain(self) -> None:
        item = chain()
        previous = RunCheckpoint(
            meta=meta("checkpoint-authorized"),
            status=RunStatus.AUTHORIZED,
            run_revision=6,
            verification_ref=item.verification.to_ref(),
            proposal_ref=item.proposal.to_ref(),
            authorization_ref=item.authorization.to_ref(),
        )
        invalid_command = item.command.model_copy(
            update={"idempotency_key": fingerprint_text("forged-command-key")}
        )
        target = RunCheckpoint(
            meta=meta("checkpoint-command-ready"),
            status=RunStatus.COMMAND_READY,
            run_revision=7,
            usage=RunUsage(state_changing_actions=1),
            verification_ref=previous.verification_ref,
            proposal_ref=previous.proposal_ref,
            authorization_ref=previous.authorization_ref,
            command_ref=invalid_command.to_ref(),
        )
        with self.assertRaises(InvariantViolation):
            assert_checkpoint_transition(
                context(),
                previous,
                target,
                verification=item.verification,
                proposal=item.proposal,
                authorization=item.authorization,
                evidence_items=(item.evidence,),
                now=NOW,
                command=invalid_command,
            )


if __name__ == "__main__":
    unittest.main()
