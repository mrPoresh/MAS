from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    MARK_OPERATOR_REQUIRED_ACTION_REF,
    REQUEST_BONUS_ACTION_REF,
    STORE_REPLY_ACTION_REF,
    STORE_REPLY_POLICY_REF,
    default_action_dependency_lock,
)
from intent_platform.application.reply_delivery import (
    DELIVERY_DEADLINE_SECONDS,
    SUCCESS_REPLY_TEMPLATES,
    PreparedDeliveryRun,
    build_reply_plan,
    prepare_receipt_backed_delivery,
)
from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    MarkOperatorRequiredArgs,
    RequestBonusArgs,
    RevisionFence,
)
from intent_platform.domain.enums import (
    ActionName,
    IntentId,
    ReceiptStatus,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.read_outcomes import (
    CombinedReadOnlyResponse,
    ResponseIntentPart,
)
from pydantic import ValidationError

NOW = datetime(2026, 8, 24, 10, 0, tzinfo=UTC)
TENANT = "tenant-a"
SUBJECT = "subject-1"
CONVERSATION = "conversation-1"
PARENT_TURN = "turn-parent-1"
PARENT_RUN = "run-parent-1"
LOCK = default_action_dependency_lock()


def _meta(
    artifact_id: str,
    *,
    run_id: str = PARENT_RUN,
    tenant_id: str = TENANT,
    created_at: datetime = NOW,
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
        scenario_ref=LOCK.scenario,
        dependency_lock=LOCK,
        deadline_at=NOW + timedelta(seconds=20),
    )


def _response(
    action: ActionName,
    *,
    language: str = "en",
) -> CombinedReadOnlyResponse:
    if action == ActionName.REQUEST_BONUS:
        intent_id = IntentId.BONUS_REQUEST
    else:
        intent_id = IntentId.TECHNICAL_ISSUE
    text = "This pre-action response must never be reused as final success."
    part = ResponseIntentPart(
        meta=_meta("response-part-1", created_at=NOW - timedelta(seconds=1)),
        intent_id=intent_id,
        decision=VerificationDecision.APPROVED,
        reason_codes=("authoritative_read_complete",),
        text=text,
    )
    return CombinedReadOnlyResponse(
        meta=_meta("combined-response-1", created_at=NOW - timedelta(seconds=1)),
        verification_ref=_artifact_ref("verification-1", "verification_result"),
        language=language,
        intent_parts=(part,),
        aggregate_decision=VerificationDecision.APPROVED,
        partial=False,
        clarification_required=False,
        handoff_required=action == ActionName.MARK_OPERATOR_REQUIRED,
        text=text,
    )


def _clarification_response() -> CombinedReadOnlyResponse:
    part = ResponseIntentPart(
        meta=_meta("response-part-clarification", created_at=NOW - timedelta(seconds=1)),
        intent_id=IntentId.BONUS_REQUEST,
        decision=VerificationDecision.NEEDS_CLARIFICATION,
        reason_codes=("clarification_required",),
        text="Please provide the missing details.",
    )
    return CombinedReadOnlyResponse(
        meta=_meta("combined-response-clarification", created_at=NOW - timedelta(seconds=1)),
        verification_ref=_artifact_ref("verification-clarification", "verification_result"),
        language="en",
        intent_parts=(part,),
        aggregate_decision=VerificationDecision.NEEDS_CLARIFICATION,
        partial=True,
        clarification_required=True,
        handoff_required=False,
        text=part.text,
    )


def _source_command(parent: RunContext, action: ActionName) -> ActionCommand:
    binding = next(item for item in LOCK.action_bindings if item.action == action)
    arguments: RequestBonusArgs | MarkOperatorRequiredArgs
    if action == ActionName.REQUEST_BONUS:
        action_ref = REQUEST_BONUS_ACTION_REF
        arguments = RequestBonusArgs(tenant_id=TENANT, subject_id=SUBJECT)
    else:
        action_ref = MARK_OPERATOR_REQUIRED_ACTION_REF
        arguments = MarkOperatorRequiredArgs(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            reason_code="operator_required",
        )
    fence = RevisionFence(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        expected_conversation_revision=parent.conversation_revision,
        subject_id=SUBJECT,
        expected_subject_revision=parent.subject_revision,
    )
    command_id = f"source-{action.value}-command"
    return ActionCommand(
        meta=_meta(command_id, created_at=NOW + timedelta(seconds=1)),
        command_id=command_id,
        action=action,
        action_ref=action_ref,
        arguments=arguments,
        proposal_ref=_artifact_ref("business-proposal-1", "action_proposal"),
        authorization_ref=_artifact_ref(
            "business-authorization-1", "authorization_record"
        ),
        action_binding_ref=binding.binding_ref,
        revision_fence=fence,
        idempotency_key=fingerprint_text(f"source:{action.value}:idempotency"),
        deadline_at=NOW + timedelta(seconds=10),
        dependency_fingerprint=parent.dependency_lock.canonical_fingerprint(),
    )


def _source_receipt(command: ActionCommand) -> ExecutionReceipt:
    binding = next(
        item
        for item in LOCK.action_bindings
        if item.binding_ref == command.action_binding_ref
    )
    if command.action == ActionName.REQUEST_BONUS:
        after_subject = 8
        after_conversation = 4
        result_code = "bonus_request_added"
    else:
        after_subject = 7
        after_conversation = 5
        result_code = "operator_required_marked"
    receipt_id = f"source-{command.action.value}-receipt"
    return ExecutionReceipt(
        meta=_meta(receipt_id, created_at=NOW + timedelta(seconds=2)),
        receipt_id=receipt_id,
        command_ref=command.to_ref(),
        executor_ref=binding.executor_ref,
        action_binding_ref=binding.binding_ref,
        idempotency_key=command.idempotency_key,
        status=ReceiptStatus.COMPLETED,
        before_subject_revision=7,
        after_subject_revision=after_subject,
        before_conversation_revision=4,
        after_conversation_revision=after_conversation,
        result_code=result_code,
    )


def _prepared(
    action: ActionName = ActionName.REQUEST_BONUS,
    *,
    language: str = "en",
) -> PreparedDeliveryRun:
    parent = _parent_context()
    plan = build_reply_plan(parent, _response(action, language=language), action, NOW)
    command = _source_command(parent, action)
    receipt = _source_receipt(command)
    return prepare_receipt_backed_delivery(
        parent,
        plan,
        command,
        receipt,
        NOW + timedelta(seconds=3),
    )


class ReplyPlanBuilderTests(unittest.TestCase):
    def test_all_allowlisted_templates_are_versioned_and_truthful(self) -> None:
        self.assertEqual(8, len(SUCCESS_REPLY_TEMPLATES))
        self.assertEqual(
            8,
            len({template.template_ref for template in SUCCESS_REPLY_TEMPLATES}),
        )
        parent = _parent_context()
        for action in (
            ActionName.REQUEST_BONUS,
            ActionName.MARK_OPERATOR_REQUIRED,
        ):
            for language in ("en", "pl", "de", "ru"):
                with self.subTest(action=action, language=language):
                    plan = build_reply_plan(
                        parent,
                        _response(action, language=language),
                        action,
                        NOW,
                    )
                    self.assertEqual(language, plan.language)
                    self.assertEqual("1.0.0", plan.template_ref.version)
                    self.assertEqual("reply-template", plan.template_ref.kind)
                    self.assertNotIn("pre-action", plan.text)

    def test_reply_plan_is_exactly_replayable(self) -> None:
        parent = _parent_context()
        response = _response(ActionName.REQUEST_BONUS, language="ru")

        first = build_reply_plan(
            parent,
            response,
            ActionName.REQUEST_BONUS,
            NOW,
        )
        replay = build_reply_plan(
            parent,
            response,
            ActionName.REQUEST_BONUS,
            NOW,
        )

        self.assertEqual(first, replay)
        self.assertIn("для проверки", first.text)

    def test_reply_plan_fails_closed_for_action_language_and_scope(self) -> None:
        parent = _parent_context()
        bonus_response = _response(ActionName.REQUEST_BONUS)
        with self.assertRaises(ValueError):
            build_reply_plan(parent, bonus_response, ActionName.STORE_REPLY, NOW)
        with self.assertRaises(ValueError):
            build_reply_plan(
                parent,
                _response(ActionName.REQUEST_BONUS, language="fr"),
                ActionName.REQUEST_BONUS,
                NOW,
            )
        with self.assertRaises(ValueError):
            build_reply_plan(
                parent,
                bonus_response,
                ActionName.MARK_OPERATOR_REQUIRED,
                NOW,
            )

        crossed_meta = bonus_response.meta.model_copy(update={"tenant_id": "tenant-b"})
        crossed = bonus_response.model_copy(update={"meta": crossed_meta})
        with self.assertRaises(ValueError):
            build_reply_plan(parent, crossed, ActionName.REQUEST_BONUS, NOW)
        with self.assertRaises(ValueError):
            build_reply_plan(
                parent,
                bonus_response,
                ActionName.REQUEST_BONUS,
                parent.deadline_at + timedelta(microseconds=1),
            )

    def test_operator_reply_plan_can_be_fixed_for_committed_clarification_handoff(self) -> None:
        plan = build_reply_plan(
            _parent_context(),
            _clarification_response(),
            ActionName.MARK_OPERATOR_REQUIRED,
            NOW,
        )

        self.assertEqual(ActionName.MARK_OPERATOR_REQUIRED.value, "mark_operator_required")
        self.assertEqual("Your request for an operator has been recorded.", plan.text)


class ReceiptBackedDeliveryBuilderTests(unittest.TestCase):
    def test_prepares_one_exact_command_ready_child_and_replays(self) -> None:
        prepared = _prepared()
        replay = _prepared()

        self.assertEqual(prepared, replay)
        self.assertEqual(1, prepared.lineage.depth)
        self.assertNotEqual(
            prepared.parent_context.run_id,
            prepared.child_context.run_id,
        )
        self.assertNotEqual(
            prepared.parent_context.turn_id,
            prepared.child_context.turn_id,
        )
        self.assertEqual(RunStatus.COMMAND_READY, prepared.child_fence.status)
        self.assertEqual(prepared.commit, prepared.child_fence.action_commit)
        self.assertEqual((prepared.command,), prepared.commands)
        self.assertEqual(ActionName.STORE_REPLY, prepared.command.action)
        self.assertEqual(0, prepared.model_calls)
        self.assertEqual(0, prepared.read_calls)
        self.assertEqual(1, prepared.state_changes_planned)
        self.assertEqual(
            prepared.source_receipt.after_subject_revision,
            prepared.child_context.subject_revision,
        )
        self.assertEqual(
            prepared.source_receipt.after_conversation_revision,
            prepared.child_context.conversation_revision,
        )
        self.assertEqual(
            prepared.proposal.meta.created_at
            + timedelta(seconds=DELIVERY_DEADLINE_SECONDS),
            prepared.child_context.deadline_at,
        )
        self.assertEqual(
            (DENY_BY_DEFAULT_POLICY_REF, STORE_REPLY_POLICY_REF),
            prepared.authorization.policy_refs,
        )
        self.assertEqual(STORE_REPLY_ACTION_REF, prepared.command.action_ref)

    def test_operator_receipt_advances_conversation_and_uses_honest_template(self) -> None:
        prepared = _prepared(ActionName.MARK_OPERATOR_REQUIRED, language="de")

        self.assertEqual(7, prepared.child_context.subject_revision)
        self.assertEqual(5, prepared.child_context.conversation_revision)
        self.assertIn("erfasst", prepared.reply_plan.text)
        self.assertEqual(prepared.reply_plan.text, prepared.proposal.arguments.text)

    def test_requires_completed_non_delivery_parent_and_pre_receipt_plan(self) -> None:
        prepared = _prepared()
        failed = prepared.source_receipt.model_copy(
            update={
                "status": ReceiptStatus.FAILED,
                "after_subject_revision": prepared.source_receipt.before_subject_revision,
            }
        )
        with self.assertRaises(ValueError):
            prepare_receipt_backed_delivery(
                prepared.parent_context,
                prepared.reply_plan,
                prepared.source_command,
                failed,
                prepared.proposal.meta.created_at,
            )

        delivery_parent = prepared.source_command.model_copy(
            update={"action": ActionName.STORE_REPLY}
        )
        with self.assertRaises(ValueError):
            prepare_receipt_backed_delivery(
                prepared.parent_context,
                prepared.reply_plan,
                delivery_parent,
                prepared.source_receipt,
                prepared.proposal.meta.created_at,
            )

        late_meta = prepared.reply_plan.meta.model_copy(
            update={
                "created_at": prepared.source_receipt.meta.created_at
                + timedelta(microseconds=1)
            }
        )
        late_plan = prepared.reply_plan.model_copy(update={"meta": late_meta})
        with self.assertRaises(ValidationError):
            prepare_receipt_backed_delivery(
                prepared.parent_context,
                late_plan,
                prepared.source_command,
                prepared.source_receipt,
                prepared.proposal.meta.created_at,
            )

        equal_meta = prepared.reply_plan.meta.model_copy(
            update={"created_at": prepared.source_receipt.meta.created_at}
        )
        equal_plan = prepared.reply_plan.model_copy(update={"meta": equal_meta})
        equal_timestamp = prepare_receipt_backed_delivery(
            prepared.parent_context,
            equal_plan,
            prepared.source_command,
            prepared.source_receipt,
            prepared.proposal.meta.created_at,
        )
        self.assertEqual(
            prepared.source_receipt.meta.created_at,
            equal_timestamp.reply_plan.meta.created_at,
        )

    def test_requires_default_store_reply_policy_action_and_binding_pins(self) -> None:
        prepared = _prepared()
        lock_without_policy = prepared.parent_context.dependency_lock.model_copy(
            update={
                "policies": tuple(
                    ref
                    for ref in prepared.parent_context.dependency_lock.policies
                    if ref != STORE_REPLY_POLICY_REF
                )
            }
        )
        parent_without_policy = prepared.parent_context.model_copy(
            update={"dependency_lock": lock_without_policy}
        )
        with self.assertRaises(ValueError):
            prepare_receipt_backed_delivery(
                parent_without_policy,
                prepared.reply_plan,
                prepared.source_command,
                prepared.source_receipt,
                prepared.proposal.meta.created_at,
            )

        lock_without_binding = prepared.parent_context.dependency_lock.model_copy(
            update={
                "action_bindings": tuple(
                    binding
                    for binding in prepared.parent_context.dependency_lock.action_bindings
                    if binding.action != ActionName.STORE_REPLY
                )
            }
        )
        parent_without_binding = prepared.parent_context.model_copy(
            update={"dependency_lock": lock_without_binding}
        )
        with self.assertRaises(ValueError):
            prepare_receipt_backed_delivery(
                parent_without_binding,
                prepared.reply_plan,
                prepared.source_command,
                prepared.source_receipt,
                prepared.proposal.meta.created_at,
            )

    def test_prepared_contract_rejects_policy_usage_command_and_revision_tampering(self) -> None:
        prepared = _prepared()
        payload = prepared.model_dump(mode="python")

        unauthorized = prepared.authorization.model_copy(
            update={"policy_refs": (STORE_REPLY_POLICY_REF,)}
        )
        with self.assertRaises(ValidationError):
            PreparedDeliveryRun.model_validate(
                {**payload, "authorization": unauthorized},
                strict=True,
            )

        with self.assertRaises(ValidationError):
            PreparedDeliveryRun.model_validate(
                {**payload, "model_calls": 1},
                strict=True,
            )
        with self.assertRaises(ValidationError):
            PreparedDeliveryRun.model_validate(
                {**payload, "commands": (prepared.command, prepared.command)},
                strict=True,
            )

        stale_child = prepared.child_context.model_copy(
            update={
                "conversation_revision": prepared.child_context.conversation_revision + 1
            }
        )
        with self.assertRaises(ValidationError):
            PreparedDeliveryRun.model_validate(
                {**payload, "child_context": stale_child},
                strict=True,
            )

        crossed_command = prepared.command.model_copy(
            update={"idempotency_key": fingerprint_text("crossed-key")}
        )
        with self.assertRaises(ValidationError):
            PreparedDeliveryRun.model_validate(
                {**payload, "commands": (crossed_command,)},
                strict=True,
            )


if __name__ == "__main__":
    unittest.main()
