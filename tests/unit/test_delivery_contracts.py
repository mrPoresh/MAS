from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.domain.assembly import ActionCommitBoundary, ActiveRunFence
from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    TenantScope,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import ActionBindingLock, DependencyLock, RunContext
from intent_platform.domain.decisions import (
    AuthorizationRecord,
    RequestBonusArgs,
    RevisionFence,
    StoreReplyArgs,
)
from intent_platform.domain.delivery import (
    DeliveryLineage,
    DeliveryRunBundle,
    ReceiptBackedDeliveryProposal,
    ReplyPlan,
    expected_delivery_child_run_id,
    expected_delivery_child_turn_id,
    expected_delivery_command_id,
    expected_delivery_idempotency_key,
    expected_delivery_idempotency_scope,
    expected_delivery_proposal_id,
    expected_delivery_turn_fingerprint,
    expected_reply_plan_id,
)
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    ReceiptStatus,
    RiskLevel,
    RunStatus,
)
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.limits import ExecutionLimits
from pydantic import ValidationError

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)
TENANT = "tenant-a"
PARENT_RUN = "run-business-1"
PARENT_TURN = "turn-user-1"
CONVERSATION = "conversation-1"
SUBJECT = "user-1"


def _ref(kind: str, definition_id: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:v1"),
    )


SCENARIO = _ref("scenario", "support")
PROMPT = _ref("prompt", "understand")
MODEL = _ref("model", "gpt-profile")
BUSINESS_POLICY = _ref("policy", "request-bonus")
DELIVERY_POLICY = _ref("policy", "receipt-backed-delivery")
REQUEST_ACTION = _ref("action", "request-bonus")
DELIVERY_ACTION = _ref("action", "store-reply")
REQUEST_BINDING = _ref("action-binding", "request-bonus")
DELIVERY_BINDING = _ref("action-binding", "store-reply")
REQUEST_EXECUTOR = _ref("executor", "request-bonus")
DELIVERY_EXECUTOR = _ref("executor", "store-reply")
REPLY_TEMPLATE = _ref("reply-template", "bonus-request-completed")

LOCK = DependencyLock(
    scenario=SCENARIO,
    prompt_bundle=PROMPT,
    model_profile=MODEL,
    policies=(BUSINESS_POLICY, DELIVERY_POLICY),
    actions=(REQUEST_ACTION, DELIVERY_ACTION),
    action_bindings=(
        ActionBindingLock(
            action=ActionName.REQUEST_BONUS,
            action_ref=REQUEST_ACTION,
            binding_ref=REQUEST_BINDING,
            executor_ref=REQUEST_EXECUTOR,
        ),
        ActionBindingLock(
            action=ActionName.STORE_REPLY,
            action_ref=DELIVERY_ACTION,
            binding_ref=DELIVERY_BINDING,
            executor_ref=DELIVERY_EXECUTOR,
        ),
    ),
)


def _meta(
    artifact_id: str,
    *,
    run_id: str,
    created_at: datetime = NOW,
    tenant_id: str = TENANT,
) -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id=tenant_id,
        run_id=run_id,
        created_at=created_at,
    )


def _artifact_ref(
    artifact_id: str,
    artifact_kind: str,
    *,
    run_id: str = PARENT_RUN,
    tenant_id: str = TENANT,
) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=artifact_id,
        artifact_kind=artifact_kind,
        tenant_id=tenant_id,
        run_id=run_id,
        fingerprint=fingerprint_text(f"{tenant_id}:{run_id}:{artifact_kind}:{artifact_id}"),
    )


def _parent_context() -> RunContext:
    return RunContext(
        tenant_id=TENANT,
        subject_id=SUBJECT,
        conversation_id=CONVERSATION,
        turn_id=PARENT_TURN,
        turn_fingerprint=fingerprint_text("parent-turn"),
        run_id=PARENT_RUN,
        conversation_revision=4,
        subject_revision=7,
        scenario_ref=SCENARIO,
        dependency_lock=LOCK,
        deadline_at=NOW + timedelta(minutes=2),
    )


def _source_command(parent: RunContext) -> ActionCommand:
    fence = RevisionFence(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        expected_conversation_revision=parent.conversation_revision,
        subject_id=SUBJECT,
        expected_subject_revision=parent.subject_revision,
    )
    return ActionCommand(
        meta=_meta("business-command-1", run_id=PARENT_RUN),
        command_id="business-command-1",
        action=ActionName.REQUEST_BONUS,
        action_ref=REQUEST_ACTION,
        arguments=RequestBonusArgs(tenant_id=TENANT, subject_id=SUBJECT),
        proposal_ref=_artifact_ref("business-proposal-1", "action_proposal"),
        authorization_ref=_artifact_ref("business-authorization-1", "authorization_record"),
        action_binding_ref=REQUEST_BINDING,
        revision_fence=fence,
        idempotency_key=fingerprint_text("business-idempotency"),
        deadline_at=NOW + timedelta(seconds=30),
        dependency_fingerprint=parent.dependency_lock.canonical_fingerprint(),
    )


def _source_receipt(command: ActionCommand) -> ExecutionReceipt:
    return ExecutionReceipt(
        meta=_meta(
            "business-receipt-1",
            run_id=PARENT_RUN,
            created_at=NOW + timedelta(seconds=1),
        ),
        receipt_id="business-receipt-1",
        command_ref=command.to_ref(),
        executor_ref=REQUEST_EXECUTOR,
        action_binding_ref=REQUEST_BINDING,
        idempotency_key=command.idempotency_key,
        status=ReceiptStatus.COMPLETED,
        before_subject_revision=7,
        after_subject_revision=8,
        before_conversation_revision=4,
        after_conversation_revision=4,
        result_code="bonus_request_added",
    )


def _reply_plan(source_receipt: ExecutionReceipt) -> ReplyPlan:
    source_response = _artifact_ref(
        "combined-response-1",
        "combined_read_only_response",
    )
    text = "Your loyalty bonus request was submitted."
    plan_id = expected_reply_plan_id(
        tenant_id=TENANT,
        parent_run_id=PARENT_RUN,
        conversation_id=CONVERSATION,
        source_response_ref=source_response,
        template_ref=REPLY_TEMPLATE,
        language="en",
        text=text,
    )
    return ReplyPlan(
        meta=_meta(
            plan_id,
            run_id=PARENT_RUN,
            created_at=source_receipt.meta.created_at - timedelta(milliseconds=1),
        ),
        plan_id=plan_id,
        conversation_id=CONVERSATION,
        source_response_ref=source_response,
        template_ref=REPLY_TEMPLATE,
        language="en",
        text=text,
        text_fingerprint=fingerprint_text(text),
    )


def _lineage(
    command: ActionCommand,
    receipt: ExecutionReceipt,
) -> DeliveryLineage:
    return DeliveryLineage(
        tenant_id=TENANT,
        parent_run_id=PARENT_RUN,
        parent_turn_id=PARENT_TURN,
        parent_command_ref=command.to_ref(),
        source_receipt_ref=receipt.to_ref(),
        child_run_id=expected_delivery_child_run_id(
            tenant_id=TENANT,
            parent_run_id=PARENT_RUN,
            parent_turn_id=PARENT_TURN,
            parent_command_ref=command.to_ref(),
            source_receipt_ref=receipt.to_ref(),
        ),
        child_turn_id=expected_delivery_child_turn_id(
            tenant_id=TENANT,
            parent_run_id=PARENT_RUN,
            parent_turn_id=PARENT_TURN,
            parent_command_ref=command.to_ref(),
            source_receipt_ref=receipt.to_ref(),
        ),
    )


def _bundle() -> DeliveryRunBundle:
    parent = _parent_context()
    source_command = _source_command(parent)
    source_receipt = _source_receipt(source_command)
    plan = _reply_plan(source_receipt)
    lineage = _lineage(source_command, source_receipt)
    child = RunContext(
        tenant_id=TENANT,
        subject_id=SUBJECT,
        conversation_id=CONVERSATION,
        turn_id=lineage.child_turn_id,
        turn_fingerprint=expected_delivery_turn_fingerprint(lineage, plan),
        run_id=lineage.child_run_id,
        conversation_revision=source_receipt.after_conversation_revision,
        subject_revision=source_receipt.after_subject_revision,
        scenario_ref=SCENARIO,
        dependency_lock=LOCK,
        deadline_at=NOW + timedelta(minutes=1),
    )
    arguments = StoreReplyArgs(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        language=plan.language,
        text=plan.text,
    )
    proposal_id = expected_delivery_proposal_id(
        tenant_id=TENANT,
        child_run_id=child.run_id,
        source_receipt_ref=source_receipt.to_ref(),
        reply_plan_ref=plan.to_ref(),
        arguments_fingerprint=arguments.canonical_fingerprint(),
    )
    fence = RevisionFence(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        expected_conversation_revision=child.conversation_revision,
        subject_id=SUBJECT,
        expected_subject_revision=child.subject_revision,
    )
    proposal = ReceiptBackedDeliveryProposal(
        meta=_meta(
            proposal_id,
            run_id=child.run_id,
            created_at=NOW + timedelta(seconds=2),
        ),
        proposal_id=proposal_id,
        action_ref=DELIVERY_ACTION,
        arguments=arguments,
        reply_plan_ref=plan.to_ref(),
        source_receipt_ref=source_receipt.to_ref(),
        source_receipt_fingerprint=source_receipt.canonical_fingerprint(),
        revision_fence=fence,
        idempotency_scope=expected_delivery_idempotency_scope(child, lineage),
        arguments_fingerprint=arguments.canonical_fingerprint(),
    )
    authorization = AuthorizationRecord(
        meta=_meta(
            "delivery-authorization-1",
            run_id=child.run_id,
            created_at=NOW + timedelta(seconds=2),
        ),
        authorization_id="delivery-authorization-1",
        proposal_ref=proposal.to_ref(),
        proposal_fingerprint=proposal.canonical_fingerprint(),
        decision=AuthorizationDecision.ALLOWED,
        policy_refs=(DELIVERY_POLICY,),
        checked_scope=TenantScope(tenant_id=TENANT),
        checked_subject_id=SUBJECT,
        checked_revision_fence=fence,
        risk_level=RiskLevel.LOW,
        reason_codes=("completed_business_receipt_verified",),
        valid_until=NOW + timedelta(minutes=1),
        emergency_deny_epoch=0,
    )
    command_id = expected_delivery_command_id(child, proposal)
    command = ActionCommand(
        meta=_meta(
            command_id,
            run_id=child.run_id,
            created_at=NOW + timedelta(seconds=2),
        ),
        command_id=command_id,
        action=ActionName.STORE_REPLY,
        action_ref=DELIVERY_ACTION,
        arguments=arguments,
        proposal_ref=proposal.to_ref(),
        authorization_ref=authorization.to_ref(),
        action_binding_ref=DELIVERY_BINDING,
        revision_fence=fence,
        idempotency_key=expected_delivery_idempotency_key(child, proposal),
        deadline_at=NOW + timedelta(seconds=30),
        dependency_fingerprint=child.dependency_lock.canonical_fingerprint(),
    )
    committed_at = NOW + timedelta(seconds=3)
    commit = ActionCommitBoundary(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        turn_id=child.turn_id,
        run_id=child.run_id,
        action_commit_id="action-commit-"
        + fingerprint_text("\x1f".join((TENANT, child.run_id, command.command_id))),
        command_id=command.command_id,
        run_revision=1,
        conversation_revision=child.conversation_revision,
        turn_high_watermark=child.conversation_revision,
        committed_at=committed_at,
    )
    child_fence = ActiveRunFence(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        turn_id=child.turn_id,
        run_id=child.run_id,
        run_revision=2,
        conversation_revision=child.conversation_revision,
        turn_high_watermark=child.conversation_revision,
        status=RunStatus.COMPLETED,
        action_commit=commit,
    )
    receipt = ExecutionReceipt(
        meta=_meta(
            "delivery-receipt-1",
            run_id=child.run_id,
            created_at=NOW + timedelta(seconds=4),
        ),
        receipt_id="delivery-receipt-1",
        command_ref=command.to_ref(),
        executor_ref=DELIVERY_EXECUTOR,
        action_binding_ref=DELIVERY_BINDING,
        idempotency_key=command.idempotency_key,
        status=ReceiptStatus.COMPLETED,
        before_subject_revision=child.subject_revision,
        after_subject_revision=child.subject_revision,
        before_conversation_revision=child.conversation_revision,
        after_conversation_revision=child.conversation_revision + 1,
        result_code="reply_stored",
    )
    return DeliveryRunBundle(
        parent_context=parent,
        child_context=child,
        lineage=lineage,
        reply_plan=plan,
        source_command=source_command,
        source_receipt=source_receipt,
        proposal=proposal,
        authorization=authorization,
        commit=commit,
        child_fence=child_fence,
        commands=(command,),
        receipt=receipt,
    )


class DeliveryContractTests(unittest.TestCase):
    def test_valid_bundle_is_a_deterministic_depth_one_child(self) -> None:
        bundle = _bundle()

        self.assertEqual(1, bundle.lineage.depth)
        self.assertNotEqual(bundle.parent_context.run_id, bundle.child_context.run_id)
        self.assertNotEqual(bundle.parent_context.turn_id, bundle.child_context.turn_id)
        self.assertEqual(ActionName.STORE_REPLY, bundle.command.action)
        self.assertEqual(ReceiptStatus.COMPLETED, bundle.source_receipt.status)
        self.assertEqual(1, bundle.child_context.limits.max_state_changing_actions)

        replay = _bundle()
        self.assertEqual(bundle.lineage, replay.lineage)
        self.assertEqual(bundle.reply_plan, replay.reply_plan)
        self.assertEqual(bundle.proposal, replay.proposal)
        self.assertEqual(bundle.command, replay.command)

    def test_lineage_refuses_depth_two_or_reused_parent_ids(self) -> None:
        bundle = _bundle()
        payload = bundle.lineage.model_dump(mode="python")
        payload["depth"] = 2
        with self.assertRaises(ValidationError):
            DeliveryLineage.model_validate(payload)

        payload["depth"] = 1
        payload["child_run_id"] = bundle.lineage.parent_run_id
        with self.assertRaises(ValidationError):
            DeliveryLineage.model_validate(payload)

        payload["child_run_id"] = bundle.lineage.child_run_id
        payload["child_turn_id"] = bundle.lineage.parent_turn_id
        with self.assertRaises(ValidationError):
            DeliveryLineage.model_validate(payload)

    def test_reply_plan_and_proposal_are_content_addressed(self) -> None:
        bundle = _bundle()

        with self.assertRaises(ValidationError):
            ReplyPlan.model_validate(
                {
                    **bundle.reply_plan.model_dump(mode="python"),
                    "text": "A different claim.",
                }
            )
        with self.assertRaises(ValidationError):
            ReceiptBackedDeliveryProposal.model_validate(
                {
                    **bundle.proposal.model_dump(mode="python"),
                    "source_receipt_fingerprint": fingerprint_text("another receipt"),
                }
            )
        with self.assertRaises(ValidationError):
            ReceiptBackedDeliveryProposal.model_validate(
                {
                    **bundle.proposal.model_dump(mode="python"),
                    "action": ActionName.REQUEST_BONUS,
                }
            )

    def test_only_a_completed_non_delivery_parent_can_spawn_a_child(self) -> None:
        bundle = _bundle()
        failed_source = bundle.source_receipt.model_copy(
            update={
                "status": ReceiptStatus.FAILED,
                "after_subject_revision": bundle.source_receipt.before_subject_revision,
            }
        )
        with self.assertRaises(ValidationError):
            DeliveryRunBundle(
                **{
                    **bundle.model_dump(mode="python"),
                    "source_receipt": failed_source,
                }
            )

        store_reply_parent = bundle.source_command.model_copy(
            update={"action": ActionName.STORE_REPLY}
        )
        with self.assertRaises(ValidationError):
            DeliveryRunBundle(
                **{
                    **bundle.model_dump(mode="python"),
                    "source_command": store_reply_parent,
                }
            )

    def test_bundle_allows_exactly_one_child_command(self) -> None:
        bundle = _bundle()
        with self.assertRaises(ValidationError):
            DeliveryRunBundle(
                **{
                    **bundle.model_dump(mode="python"),
                    "commands": (bundle.command, bundle.command),
                }
            )

    def test_commit_authorization_and_receipt_must_match_the_child_command(self) -> None:
        bundle = _bundle()
        refused = bundle.authorization.model_copy(
            update={"decision": AuthorizationDecision.DENIED}
        )
        with self.assertRaises(ValidationError):
            DeliveryRunBundle(
                **{
                    **bundle.model_dump(mode="python"),
                    "authorization": refused,
                }
            )

        wrong_commit = bundle.commit.model_copy(update={"command_id": "another-command"})
        with self.assertRaises(ValidationError):
            DeliveryRunBundle(
                **{
                    **bundle.model_dump(mode="python"),
                    "commit": wrong_commit,
                }
            )

        wrong_receipt = bundle.receipt.model_copy(
            update={"command_ref": bundle.source_command.to_ref()}
        )
        with self.assertRaises(ValidationError):
            DeliveryRunBundle(
                **{
                    **bundle.model_dump(mode="python"),
                    "receipt": wrong_receipt,
                }
            )

    def test_child_scope_and_single_action_ceiling_are_not_negotiable(self) -> None:
        bundle = _bundle()
        no_action_limit = bundle.child_context.model_copy(
            update={"limits": ExecutionLimits(max_state_changing_actions=0)}
        )
        with self.assertRaises(ValidationError):
            DeliveryRunBundle(
                **{
                    **bundle.model_dump(mode="python"),
                    "child_context": no_action_limit,
                }
            )

        foreign_child = bundle.child_context.model_copy(update={"tenant_id": "tenant-b"})
        with self.assertRaises(ValidationError):
            DeliveryRunBundle(
                **{
                    **bundle.model_dump(mode="python"),
                    "child_context": foreign_child,
                }
            )


if __name__ == "__main__":
    unittest.main()
