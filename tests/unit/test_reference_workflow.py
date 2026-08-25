from __future__ import annotations

import unittest
from datetime import timedelta

from intent_platform.domain.base import (
    TenantScope,
    fingerprint_artifact_refs,
    fingerprint_text,
)
from intent_platform.domain.decisions import (
    ActionProposal,
    AuthorizationRecord,
    IntentVerification,
    RequestBonusArgs,
    RevisionFence,
    VerificationResult,
)
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
    ReadCallStatus,
    ReceiptStatus,
    RiskLevel,
    RunStatus,
    SemanticStatus,
    VerificationDecision,
)
from intent_platform.domain.evidence import EvidenceFact, EvidenceItem
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.invariants import (
    expected_idempotency_key,
    expected_idempotency_scope,
)
from intent_platform.domain.retrieval import ReadCallResult, ReadCallSpec, ReadPlan
from intent_platform.testing import FakeExecutor, FakeModel, FakeReadTool
from intent_platform.testing.reference_workflow import (
    ExecutionState,
    ReferenceStep,
    ReferenceWorkflowScript,
    run_reference_workflow,
)

from tests.unit.factories import (
    ACTION,
    ACTION_BINDING,
    EXECUTOR,
    MODEL,
    NOW,
    POLICY,
    PROMPT,
    TOOL,
    VERIFIER,
    context,
    meta,
)


def understanding(intent_id: IntentId, suffix: str) -> UnderstandingResult:
    hypothesis = IntentHypothesis(
        meta=meta(f"{suffix}-intent"),
        intent_id=intent_id,
        confidence=0.96,
        explicit_action_requested=intent_id == IntentId.BONUS_REQUEST,
        risk_hints=(RiskLevel.MEDIUM,) if intent_id == IntentId.BONUS_REQUEST else (),
    )
    return UnderstandingResult(
        meta=meta(f"{suffix}-understanding").model_copy(
            update={"schema_version": "2.0"}
        ),
        turn_fingerprint=context().turn_fingerprint,
        model_input_fingerprint=fingerprint_text("text"),
        language="ru",
        semantic_status=SemanticStatus.COMPLETE,
        intents=(hypothesis,),
        model_profile_ref=MODEL,
        prompt_ref=PROMPT,
    )


def evidence(intent_id: IntentId, suffix: str) -> EvidenceItem:
    ctx = context()
    fact = EvidenceFact(
        meta=meta(f"{suffix}-fact"),
        name="available",
        raw_value=True,
        normalized_value=True,
    )
    return EvidenceItem(
        meta=meta(f"{suffix}-evidence"),
        evidence_id=f"{suffix}-evidence-1",
        intent_id=intent_id,
        subject_id=ctx.subject_id,
        purpose=f"resolve {intent_id.value}",
        source_ref=TOOL,
        revision_scope=EvidenceRevisionScope.SUBJECT,
        resource_id=ctx.subject_id,
        source_revision=ctx.subject_revision,
        observed_at=NOW,
        fresh_until=NOW + timedelta(seconds=30),
        authority=EvidenceAuthority.AUTHORITATIVE,
        classification="account.state",
        facts=(fact,),
    )


def read_artifacts(item: EvidenceItem, suffix: str) -> tuple[ReadPlan, ReadCallResult]:
    call = ReadCallSpec(
        meta=meta(f"{suffix}-call"),
        call_id=f"{suffix}-call-1",
        tool_ref=TOOL,
        purpose="load authoritative state",
    )
    plan = ReadPlan(
        meta=meta(f"{suffix}-plan"),
        calls=(call,),
        max_parallelism=1,
    )
    result = ReadCallResult(
        meta=meta(f"{suffix}-read-result"),
        call_id=call.call_id,
        tool_ref=TOOL,
        status=ReadCallStatus.COMPLETED,
        evidence_refs=(item.to_ref(),),
        duration_ms=3,
    )
    return plan, result


def verification(
    item: EvidenceItem,
    *,
    action_allowed: bool,
    suffix: str,
) -> VerificationResult:
    intent_result = IntentVerification(
        meta=meta(f"{suffix}-intent-verification"),
        intent_id=item.intent_id,
        decision=VerificationDecision.APPROVED,
        reason_codes=("verified",),
        evidence_refs=(item.to_ref(),),
        action_allowed=action_allowed,
    )
    return VerificationResult(
        meta=meta(f"{suffix}-verification"),
        verifier_ref=VERIFIER,
        policy_refs=(POLICY,),
        intent_results=(intent_result,),
        aggregate_decision=VerificationDecision.APPROVED,
        evidence_bundle_fingerprint=fingerprint_artifact_refs((item.to_ref(),)),
    )


class ReferenceWorkflowTests(unittest.TestCase):
    def test_bonus_request_runs_the_complete_action_chain(self) -> None:
        ctx = context()
        understood = understanding(IntentId.BONUS_REQUEST, "bonus")
        evidence_item = evidence(IntentId.BONUS_REQUEST, "bonus")
        plan, read_result = read_artifacts(evidence_item, "bonus")
        verified = verification(
            evidence_item,
            action_allowed=True,
            suffix="bonus",
        )
        arguments = RequestBonusArgs(
            tenant_id=ctx.tenant_id,
            subject_id=ctx.subject_id,
        )
        fence = RevisionFence(
            tenant_id=ctx.tenant_id,
            conversation_id=ctx.conversation_id,
            expected_conversation_revision=ctx.conversation_revision,
            subject_id=ctx.subject_id,
            expected_subject_revision=ctx.subject_revision,
        )
        proposal = ActionProposal(
            meta=meta("bonus-proposal"),
            proposal_id="bonus-proposal-1",
            intent_id=IntentId.BONUS_REQUEST,
            action=ActionName.REQUEST_BONUS,
            action_ref=ACTION,
            arguments=arguments,
            evidence_refs=(evidence_item.to_ref(),),
            verification_ref=verified.to_ref(),
            risk_level=RiskLevel.MEDIUM,
            revision_fence=fence,
            idempotency_scope=expected_idempotency_scope(
                ctx,
                ActionName.REQUEST_BONUS,
            ),
            arguments_fingerprint=arguments.canonical_fingerprint(),
        )
        authorization = AuthorizationRecord(
            meta=meta("bonus-authorization"),
            authorization_id="bonus-authorization-1",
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
            meta=meta("bonus-command"),
            command_id="bonus-command-1",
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
        receipt = ExecutionReceipt(
            meta=meta("bonus-receipt"),
            receipt_id="bonus-receipt-1",
            command_ref=command.to_ref(),
            executor_ref=EXECUTOR,
            action_binding_ref=ACTION_BINDING,
            idempotency_key=command.idempotency_key,
            status=ReceiptStatus.COMPLETED,
            before_subject_revision=ctx.subject_revision,
            after_subject_revision=ctx.subject_revision + 1,
            before_conversation_revision=ctx.conversation_revision,
            after_conversation_revision=ctx.conversation_revision,
            result_code="bonus_requested",
        )
        model = FakeModel((understood,))
        read_tool = FakeReadTool({read_result.call_id: read_result})
        executor = FakeExecutor({command.idempotency_key: receipt})

        outcome = run_reference_workflow(
            ctx,
            "Хочу получить бонус",
            now=NOW,
            model=model,
            read_tool=read_tool,
            script=ReferenceWorkflowScript(
                read_plan=plan,
                evidence_items=(evidence_item,),
                verification=verified,
                proposal=proposal,
                authorization=authorization,
                command=command,
                execution_state=ExecutionState(
                    conversation_revision=ctx.conversation_revision,
                    subject_revision=ctx.subject_revision,
                    emergency_deny_epoch=authorization.emergency_deny_epoch,
                ),
            ),
            executor=executor,
        )

        self.assertEqual(
            outcome.steps,
            (
                ReferenceStep.UNDERSTAND,
                ReferenceStep.READ,
                ReferenceStep.EVIDENCE,
                ReferenceStep.VERIFY,
                ReferenceStep.PROPOSE,
                ReferenceStep.AUTHORIZE,
                ReferenceStep.COMMAND,
                ReferenceStep.RECEIPT,
            ),
        )
        self.assertEqual(
            outcome.statuses,
            (
                RunStatus.CREATED,
                RunStatus.INFERRED,
                RunStatus.RETRIEVING,
                RunStatus.EVIDENCE_READY,
                RunStatus.VERIFIED,
                RunStatus.PROPOSED,
                RunStatus.AUTHORIZED,
                RunStatus.COMMAND_READY,
                RunStatus.EXECUTING,
                RunStatus.COMPLETED,
            ),
        )
        self.assertIs(outcome.command, command)
        self.assertIs(outcome.receipt, receipt)
        self.assertEqual(outcome.usage.model_calls, 1)
        self.assertEqual(outcome.usage.read_tool_calls, 1)
        self.assertEqual(outcome.usage.state_changing_actions, 1)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(len(read_tool.calls), 1)
        self.assertEqual(len(executor.calls), 1)

    def test_informational_request_completes_without_action_command(self) -> None:
        ctx = context()
        understood = understanding(IntentId.PROMOTIONS, "promotions")
        evidence_item = evidence(IntentId.PROMOTIONS, "promotions")
        plan, read_result = read_artifacts(evidence_item, "promotions")
        verified = verification(
            evidence_item,
            action_allowed=False,
            suffix="promotions",
        )
        model = FakeModel((understood,))
        read_tool = FakeReadTool({read_result.call_id: read_result})

        outcome = run_reference_workflow(
            ctx,
            "Какие акции сейчас доступны?",
            now=NOW,
            model=model,
            read_tool=read_tool,
            script=ReferenceWorkflowScript(
                read_plan=plan,
                evidence_items=(evidence_item,),
                verification=verified,
            ),
        )

        self.assertEqual(outcome.statuses[-2:], (RunStatus.VERIFIED, RunStatus.COMPLETED))
        self.assertEqual(outcome.steps[-1], ReferenceStep.PROPOSE)
        self.assertIsNone(outcome.proposal)
        self.assertIsNone(outcome.authorization)
        self.assertIsNone(outcome.command)
        self.assertIsNone(outcome.receipt)
        self.assertEqual(outcome.usage.state_changing_actions, 0)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(len(read_tool.calls), 1)


if __name__ == "__main__":
    unittest.main()
