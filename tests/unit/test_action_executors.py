from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from intent_platform.application.action_commit import CommandChain
from intent_platform.application.action_executors import (
    BONUS_BLOCKED_ROLE,
    BONUS_REQUEST_ROLE,
    ConversationMutation,
    InMemorySubjectRoles,
    MarkOperatorRequiredExecutor,
    MutationDeadlineExpired,
    MutationReplayConflict,
    MutationTransientError,
    ReplyReplayConflict,
    RequestBonusExecutor,
    StoreReplyExecutor,
    SubjectRoleGrant,
    SuccessReplyDecision,
    decide_success_reply,
)
from intent_platform.application.outbox import OutboxExecutionError, OutboxPermanentError
from intent_platform.domain.context import ActionBindingLock
from intent_platform.domain.decisions import (
    MarkOperatorRequiredArgs,
    StoreReplyArgs,
)
from intent_platform.domain.enums import ActionName, ReceiptStatus
from intent_platform.domain.execution import ActionCommand
from intent_platform.domain.invariants import expected_idempotency_scope
from pydantic import ValidationError

from tests.unit.factories import ACTION_BINDING_LOCK, EXECUTOR, NOW, context, ref
from tests.unit.test_invariants import Chain, chain

COMMAND = chain().command
SUBJECT = "user-1"
CONVERSATION = "conversation-1"


class _Handoff:
    def __init__(
        self,
        *,
        applied: bool = True,
        before_revision: int = 4,
        committed_at: datetime = NOW,
        error: Exception | None = None,
    ) -> None:
        self._applied = applied
        self._before = before_revision
        self._committed_at = committed_at
        self._error = error
        self.calls: list[dict[str, object]] = []

    def require_operator(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        reason_code: str,
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation:
        self.calls.append(
            {
                "reason_code": reason_code,
                "expected_revision": expected_revision,
                "key": idempotency_key,
                "command_fingerprint": command_fingerprint,
                "deadline_at": deadline_at,
            }
        )
        if self._error is not None:
            raise self._error
        return ConversationMutation(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            applied=self._applied,
            before_revision=self._before,
            after_revision=self._before + 1 if self._applied else self._before,
            committed_at=self._committed_at if self._applied else None,
        )


class _Replies:
    def __init__(
        self,
        *,
        applied: bool = True,
        before_revision: int = 4,
        committed_at: datetime = NOW,
        error: Exception | None = None,
    ) -> None:
        self._applied = applied
        self._before = before_revision
        self._committed_at = committed_at
        self._error = error
        self.calls: list[dict[str, object]] = []

    def store_reply(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        idempotency_key: str,
        language: str,
        text: str,
        expected_revision: int,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation:
        self.calls.append(
            {
                "language": language,
                "text": text,
                "key": idempotency_key,
                "command_fingerprint": command_fingerprint,
                "deadline_at": deadline_at,
            }
        )
        if self._error is not None:
            raise self._error
        return ConversationMutation(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            applied=self._applied,
            before_revision=self._before,
            after_revision=self._before + 1 if self._applied else self._before,
            message_id="message-out-1" if self._applied else None,
            sequence=5 if self._applied else None,
            committed_at=self._committed_at if self._applied else None,
        )


def _command(
    action: ActionName,
    *,
    arguments: object | None = None,
) -> ActionCommand:
    if action == ActionName.REQUEST_BONUS:
        return COMMAND
    ctx = context()
    binding = _binding(action)
    resolved = arguments if arguments is not None else _default_arguments(action)
    return COMMAND.model_copy(
        update={
            "action": action,
            "action_ref": binding.action_ref,
            "arguments": resolved,
            "action_binding_ref": binding.binding_ref,
            "idempotency_key": expected_idempotency_scope(ctx, action),
        }
    )


def _binding(action: ActionName) -> ActionBindingLock:
    if action == ActionName.REQUEST_BONUS:
        return ACTION_BINDING_LOCK
    slug = action.value.replace("_", "-")
    return ActionBindingLock(
        action=action,
        action_ref=ref("action", slug),
        binding_ref=ref("action-binding", f"local-{slug}"),
        executor_ref=EXECUTOR,
    )


def _default_arguments(action: ActionName) -> object:
    if action == ActionName.MARK_OPERATOR_REQUIRED:
        return MarkOperatorRequiredArgs(
            tenant_id="tenant-a",
            conversation_id=CONVERSATION,
            reason_code="operator_requested",
        )
    return StoreReplyArgs(
        tenant_id="tenant-a",
        conversation_id=CONVERSATION,
        language="ru",
        text="Готово.",
    )


def _roles(existing: tuple[str, ...] = (), *, revision: int = 7) -> InMemorySubjectRoles:
    store = InMemorySubjectRoles()
    store.seed(
        tenant_id="tenant-a",
        subject_id=SUBJECT,
        roles=existing,
        revision=revision,
    )
    return store


class RequestBonusExecutorTests(unittest.TestCase):
    def test_an_eligible_account_gains_exactly_one_bonus_request_role(self) -> None:
        store = _roles(("player",))
        executor = RequestBonusExecutor(roles=store, binding=_binding(ActionName.REQUEST_BONUS))

        receipt = executor.execute(COMMAND, now=NOW)

        self.assertEqual(ReceiptStatus.COMPLETED, receipt.status)
        self.assertEqual("bonus_request_added", receipt.result_code)
        self.assertEqual(ACTION_BINDING_LOCK.binding_ref, receipt.action_binding_ref)
        self.assertEqual(ACTION_BINDING_LOCK.executor_ref, receipt.executor_ref)
        self.assertEqual(7, receipt.before_subject_revision)
        self.assertEqual(8, receipt.after_subject_revision)
        self.assertEqual(
            ("player", BONUS_REQUEST_ROLE),
            store.roles_of(tenant_id="tenant-a", subject_id=SUBJECT),
        )

    def test_a_blocked_account_is_never_mutated(self) -> None:
        store = _roles(("player", BONUS_BLOCKED_ROLE))
        executor = RequestBonusExecutor(roles=store, binding=_binding(ActionName.REQUEST_BONUS))

        receipt = executor.execute(COMMAND, now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("bonus_blocked_role_present", receipt.result_code)
        self.assertEqual(
            receipt.before_subject_revision,
            receipt.after_subject_revision,
        )
        self.assertEqual(
            ("player", BONUS_BLOCKED_ROLE),
            store.roles_of(tenant_id="tenant-a", subject_id=SUBJECT),
        )

    def test_an_existing_request_is_never_duplicated(self) -> None:
        store = _roles(("player", BONUS_REQUEST_ROLE))
        executor = RequestBonusExecutor(roles=store, binding=_binding(ActionName.REQUEST_BONUS))

        receipt = executor.execute(COMMAND, now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("bonus_request_already_present", receipt.result_code)
        self.assertEqual(
            ("player", BONUS_REQUEST_ROLE),
            store.roles_of(tenant_id="tenant-a", subject_id=SUBJECT),
        )

    def test_exact_replay_recreates_the_original_completed_receipt(self) -> None:
        store = _roles(("player",))
        executor = RequestBonusExecutor(roles=store, binding=_binding(ActionName.REQUEST_BONUS))

        first = executor.execute(COMMAND, now=NOW)
        second = executor.execute(COMMAND, now=NOW + timedelta(minutes=5))

        self.assertEqual(ReceiptStatus.COMPLETED, first.status)
        self.assertEqual(first, second)
        self.assertEqual(
            1,
            store.roles_of(tenant_id="tenant-a", subject_id=SUBJECT).count(BONUS_REQUEST_ROLE),
        )

    def test_a_fresh_mutation_after_the_deadline_is_a_permanent_failure(self) -> None:
        executor = RequestBonusExecutor(
            roles=_roles(("player",)), binding=_binding(ActionName.REQUEST_BONUS)
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(COMMAND, now=COMMAND.deadline_at + timedelta(microseconds=1))

    def test_a_different_command_cannot_relabel_an_existing_role_as_completed(self) -> None:
        store = _roles(("player",))
        executor = RequestBonusExecutor(roles=store, binding=_binding(ActionName.REQUEST_BONUS))
        executor.execute(COMMAND, now=NOW)
        different = COMMAND.model_copy(update={"idempotency_key": "different-key"})

        receipt = executor.execute(different, now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("subject_revision_is_stale", receipt.result_code)

    def test_a_rebound_role_grant_key_is_a_permanent_outbox_failure(self) -> None:
        store = _roles(("player",))
        executor = RequestBonusExecutor(roles=store, binding=_binding(ActionName.REQUEST_BONUS))
        executor.execute(COMMAND, now=NOW)
        drifted = COMMAND.model_copy(
            update={
                "revision_fence": COMMAND.revision_fence.model_copy(
                    update={"expected_subject_revision": 6}
                )
            }
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(drifted, now=NOW + timedelta(minutes=5))

    def test_a_stale_subject_revision_is_never_mutated(self) -> None:
        store = _roles(("player",), revision=9)
        executor = RequestBonusExecutor(roles=store, binding=_binding(ActionName.REQUEST_BONUS))

        receipt = executor.execute(COMMAND, now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("subject_revision_is_stale", receipt.result_code)
        self.assertEqual(
            ("player",),
            store.roles_of(tenant_id="tenant-a", subject_id=SUBJECT),
        )

    def test_the_receipt_id_is_stable_for_one_command(self) -> None:
        first = RequestBonusExecutor(
            roles=_roles(("player",)), binding=_binding(ActionName.REQUEST_BONUS)
        ).execute(
            COMMAND, now=NOW
        )
        second = RequestBonusExecutor(
            roles=_roles(("player",)), binding=_binding(ActionName.REQUEST_BONUS)
        ).execute(
            COMMAND, now=NOW
        )

        self.assertEqual(first.receipt_id, second.receipt_id)
        self.assertEqual(first, second)

    def test_the_idempotency_scope_comes_from_tenant_turn_and_action(self) -> None:
        ctx = context()
        scope = expected_idempotency_scope(ctx, ActionName.REQUEST_BONUS)

        self.assertEqual(scope, chain().proposal.idempotency_scope)
        self.assertNotEqual(
            scope,
            expected_idempotency_scope(ctx, ActionName.STORE_REPLY),
        )
        self.assertNotEqual(
            scope,
            expected_idempotency_scope(
                ctx.model_copy(update={"turn_id": "turn-2"}),
                ActionName.REQUEST_BONUS,
            ),
        )

    def test_a_foreign_action_is_rejected_permanently(self) -> None:
        executor = RequestBonusExecutor(
            roles=_roles(), binding=_binding(ActionName.REQUEST_BONUS)
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(_command(ActionName.STORE_REPLY), now=NOW)

    def test_an_old_binding_is_rejected_before_the_executor_mutates(self) -> None:
        store = _roles(("player",))
        executor = RequestBonusExecutor(
            roles=store, binding=_binding(ActionName.REQUEST_BONUS)
        )
        old_command = COMMAND.model_copy(
            update={
                "action_binding_ref": COMMAND.action_binding_ref.model_copy(
                    update={"version": "0.9.0"}
                )
            }
        )

        with self.assertRaisesRegex(OutboxPermanentError, "another action binding"):
            executor.execute(old_command, now=NOW)

        self.assertEqual(
            ("player",),
            store.roles_of(tenant_id="tenant-a", subject_id=SUBJECT),
        )

    def test_an_executor_ref_must_be_an_executor(self) -> None:
        with self.assertRaises(ValueError):
            RequestBonusExecutor(
                roles=_roles(),
                binding=_binding(ActionName.REQUEST_BONUS).model_copy(
                    update={"executor_ref": ref("tool", "not-an-executor")}
                ),
            )


class MarkOperatorRequiredExecutorTests(unittest.TestCase):
    def test_a_handoff_flags_the_conversation_and_leaves_the_subject_alone(self) -> None:
        handoff = _Handoff()
        executor = MarkOperatorRequiredExecutor(
            handoff=handoff, binding=_binding(ActionName.MARK_OPERATOR_REQUIRED)
        )
        command = _command(ActionName.MARK_OPERATOR_REQUIRED)

        receipt = executor.execute(command, now=NOW)

        self.assertEqual(ReceiptStatus.COMPLETED, receipt.status)
        self.assertEqual("operator_required", receipt.result_code)
        self.assertEqual(4, receipt.before_conversation_revision)
        self.assertEqual(5, receipt.after_conversation_revision)
        self.assertEqual(
            receipt.before_subject_revision,
            receipt.after_subject_revision,
        )
        self.assertEqual("operator_requested", handoff.calls[0]["reason_code"])
        self.assertEqual(command.idempotency_key, handoff.calls[0]["key"])
        self.assertEqual(command.deadline_at, handoff.calls[0]["deadline_at"])

    def test_handoff_replay_uses_the_original_mutation_time(self) -> None:
        handoff = _Handoff(committed_at=NOW)
        executor = MarkOperatorRequiredExecutor(
            handoff=handoff, binding=_binding(ActionName.MARK_OPERATOR_REQUIRED)
        )
        command = _command(ActionName.MARK_OPERATOR_REQUIRED)

        first = executor.execute(command, now=NOW)
        replayed = executor.execute(command, now=NOW + timedelta(minutes=5))

        self.assertEqual(first, replayed)

    def test_a_rebound_handoff_key_is_a_permanent_outbox_failure(self) -> None:
        executor = MarkOperatorRequiredExecutor(
            handoff=_Handoff(error=MutationReplayConflict("conflict")),
            binding=_binding(ActionName.MARK_OPERATOR_REQUIRED),
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(_command(ActionName.MARK_OPERATOR_REQUIRED), now=NOW)

    def test_an_expired_handoff_is_a_permanent_outbox_failure(self) -> None:
        executor = MarkOperatorRequiredExecutor(
            handoff=_Handoff(error=MutationDeadlineExpired("expired")),
            binding=_binding(ActionName.MARK_OPERATOR_REQUIRED),
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(_command(ActionName.MARK_OPERATOR_REQUIRED), now=NOW)

    def test_a_transient_handoff_conflict_requests_bounded_retry(self) -> None:
        executor = MarkOperatorRequiredExecutor(
            handoff=_Handoff(error=MutationTransientError("write conflict")),
            binding=_binding(ActionName.MARK_OPERATOR_REQUIRED),
        )

        with self.assertRaises(OutboxExecutionError):
            executor.execute(_command(ActionName.MARK_OPERATOR_REQUIRED), now=NOW)

    def test_a_post_deadline_handoff_provenance_fails_closed(self) -> None:
        command = _command(ActionName.MARK_OPERATOR_REQUIRED)
        executor = MarkOperatorRequiredExecutor(
            handoff=_Handoff(committed_at=command.deadline_at + timedelta(microseconds=1)),
            binding=_binding(ActionName.MARK_OPERATOR_REQUIRED),
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(command, now=NOW)

    def test_an_already_flagged_conversation_is_not_mutated_again(self) -> None:
        executor = MarkOperatorRequiredExecutor(
            handoff=_Handoff(applied=False),
            binding=_binding(ActionName.MARK_OPERATOR_REQUIRED),
        )

        receipt = executor.execute(_command(ActionName.MARK_OPERATOR_REQUIRED), now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("operator_already_required", receipt.result_code)

    def test_a_stale_conversation_revision_is_refused(self) -> None:
        executor = MarkOperatorRequiredExecutor(
            handoff=_Handoff(before_revision=6),
            binding=_binding(ActionName.MARK_OPERATOR_REQUIRED),
        )

        receipt = executor.execute(_command(ActionName.MARK_OPERATOR_REQUIRED), now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("conversation_revision_is_stale", receipt.result_code)


class StoreReplyExecutorTests(unittest.TestCase):
    def test_a_reply_is_stored_under_its_own_command_and_receipt(self) -> None:
        replies = _Replies()
        executor = StoreReplyExecutor(
            replies=replies, binding=_binding(ActionName.STORE_REPLY)
        )
        command = _command(ActionName.STORE_REPLY)

        receipt = executor.execute(command, now=NOW)

        self.assertEqual(ReceiptStatus.COMPLETED, receipt.status)
        self.assertEqual("reply_stored", receipt.result_code)
        self.assertEqual(5, receipt.after_conversation_revision)
        self.assertEqual("Готово.", replies.calls[0]["text"])
        self.assertEqual(command.idempotency_key, replies.calls[0]["key"])
        self.assertEqual(command.deadline_at, replies.calls[0]["deadline_at"])

    def test_a_newer_conversation_revision_is_after_the_minimum_not_stale(self) -> None:
        executor = StoreReplyExecutor(
            replies=_Replies(before_revision=9),
            binding=_binding(ActionName.STORE_REPLY),
        )

        receipt = executor.execute(_command(ActionName.STORE_REPLY), now=NOW)

        self.assertEqual(ReceiptStatus.COMPLETED, receipt.status)
        self.assertEqual(9, receipt.before_conversation_revision)
        self.assertEqual(10, receipt.after_conversation_revision)

    def test_handoff_and_reply_never_share_a_command_or_a_receipt(self) -> None:
        handoff_command = _command(ActionName.MARK_OPERATOR_REQUIRED)
        reply_command = _command(ActionName.STORE_REPLY)
        handoff_receipt = MarkOperatorRequiredExecutor(
            handoff=_Handoff(),
            binding=_binding(ActionName.MARK_OPERATOR_REQUIRED),
        ).execute(handoff_command, now=NOW)
        reply_receipt = StoreReplyExecutor(
            replies=_Replies(),
            binding=_binding(ActionName.STORE_REPLY),
        ).execute(reply_command, now=NOW)

        self.assertNotEqual(handoff_command.idempotency_key, reply_command.idempotency_key)
        self.assertNotEqual(handoff_receipt.receipt_id, reply_receipt.receipt_id)
        self.assertNotEqual(handoff_receipt.command_ref, reply_receipt.command_ref)

    def test_a_replayed_reply_is_not_stored_twice(self) -> None:
        executor = StoreReplyExecutor(
            replies=_Replies(applied=False), binding=_binding(ActionName.STORE_REPLY)
        )

        receipt = executor.execute(_command(ActionName.STORE_REPLY), now=NOW)

        self.assertEqual(ReceiptStatus.REJECTED_STALE, receipt.status)
        self.assertEqual("reply_already_stored", receipt.result_code)

    def test_exact_replay_recreates_the_original_completed_receipt(self) -> None:
        command = _command(ActionName.STORE_REPLY)
        replies = _Replies(committed_at=NOW)
        executor = StoreReplyExecutor(
            replies=replies, binding=_binding(ActionName.STORE_REPLY)
        )

        first = executor.execute(command, now=NOW)
        replayed = executor.execute(command, now=NOW + timedelta(minutes=5))

        self.assertEqual(ReceiptStatus.COMPLETED, replayed.status)
        self.assertEqual(first, replayed)

    def test_a_rebound_delivery_key_is_a_permanent_outbox_failure(self) -> None:
        executor = StoreReplyExecutor(
            replies=_Replies(error=ReplyReplayConflict("conflict")),
            binding=_binding(ActionName.STORE_REPLY),
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(_command(ActionName.STORE_REPLY), now=NOW)

    def test_an_expired_reply_is_a_permanent_outbox_failure(self) -> None:
        executor = StoreReplyExecutor(
            replies=_Replies(error=MutationDeadlineExpired("expired")),
            binding=_binding(ActionName.STORE_REPLY),
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(_command(ActionName.STORE_REPLY), now=NOW)

    def test_a_post_deadline_reply_provenance_fails_closed(self) -> None:
        command = _command(ActionName.STORE_REPLY)
        executor = StoreReplyExecutor(
            replies=_Replies(committed_at=command.deadline_at + timedelta(microseconds=1)),
            binding=_binding(ActionName.STORE_REPLY),
        )

        with self.assertRaises(OutboxPermanentError):
            executor.execute(command, now=NOW)


class SuccessReplyTests(unittest.TestCase):
    def _chain(self, item: Chain) -> CommandChain:
        return CommandChain(
            verification=item.verification,
            proposal=item.proposal,
            authorization=item.authorization,
            command=item.command,
            evidence=(item.evidence,),
        )

    def _decide(
        self,
        receipt_status: ReceiptStatus,
        after_revision: int,
    ) -> SuccessReplyDecision:
        from tests.unit.test_invariants import receipt_for

        item = chain()
        return decide_success_reply(
            context(),
            self._chain(item),
            receipt_for(
                item.command,
                status=receipt_status,
                after_revision=after_revision,
            ),
            now=NOW,
            current_conversation_revision=4,
            current_subject_revision=7,
            current_emergency_deny_epoch=2,
        )

    def test_success_is_allowed_only_after_a_completed_receipt(self) -> None:
        decision = self._decide(ReceiptStatus.COMPLETED, 8)

        self.assertTrue(decision.allowed)
        self.assertEqual("completed_business_receipt", decision.reason_code)

    def test_a_non_completed_receipt_can_never_claim_success(self) -> None:
        for status in (
            ReceiptStatus.FAILED,
            ReceiptStatus.CANCELLED,
            ReceiptStatus.REJECTED_STALE,
        ):
            with self.subTest(status=status):
                decision = self._decide(status, 7)

                self.assertFalse(decision.allowed)
                self.assertEqual("receipt_did_not_complete", decision.reason_code)

    def test_an_ambiguous_receipt_can_never_claim_success(self) -> None:
        decision = self._decide(ReceiptStatus.AMBIGUOUS, 7)

        self.assertFalse(decision.allowed)
        self.assertEqual(ReceiptStatus.AMBIGUOUS, decision.receipt_status)


class MutationContractTests(unittest.TestCase):
    def test_a_granted_role_must_advance_the_revision_exactly_once(self) -> None:
        with self.assertRaises(ValidationError):
            SubjectRoleGrant(
                tenant_id="tenant-a",
                subject_id=SUBJECT,
                granted=True,
                before_revision=7,
                after_revision=9,
            )
        with self.assertRaises(ValidationError):
            SubjectRoleGrant(
                tenant_id="tenant-a",
                subject_id=SUBJECT,
                granted=True,
                before_revision=7,
                after_revision=8,
                blocking_roles=(BONUS_BLOCKED_ROLE,),
            )

    def test_a_refused_grant_cannot_move_the_revision(self) -> None:
        with self.assertRaises(ValidationError):
            SubjectRoleGrant(
                tenant_id="tenant-a",
                subject_id=SUBJECT,
                granted=False,
                before_revision=7,
                after_revision=8,
            )

    def test_a_conversation_write_moves_its_revision_exactly_once(self) -> None:
        with self.assertRaises(ValidationError):
            ConversationMutation(
                tenant_id="tenant-a",
                conversation_id=CONVERSATION,
                applied=True,
                before_revision=4,
                after_revision=4,
            )
        with self.assertRaises(ValidationError):
            ConversationMutation(
                tenant_id="tenant-a",
                conversation_id=CONVERSATION,
                applied=False,
                before_revision=4,
                after_revision=5,
            )

    def test_a_stored_message_needs_both_an_id_and_a_sequence(self) -> None:
        with self.assertRaises(ValidationError):
            ConversationMutation(
                tenant_id="tenant-a",
                conversation_id=CONVERSATION,
                applied=True,
                before_revision=4,
                after_revision=5,
                message_id="message-out-1",
            )
        with self.assertRaises(ValidationError):
            ConversationMutation(
                tenant_id="tenant-a",
                conversation_id=CONVERSATION,
                applied=True,
                before_revision=4,
                after_revision=5,
                message_id="message-out-1",
                sequence=5,
            )


if __name__ == "__main__":
    unittest.main()
