from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from intent_platform.application.action_commit import (
    ActionCommitDisposition,
    ActionCommitGate,
    ActivationState,
    CommandChain,
)
from intent_platform.application.action_executors import (
    BONUS_REQUEST_ROLE,
    ConversationMutation,
    InMemorySubjectRoles,
    RequestBonusExecutor,
    StoreReplyExecutor,
    decide_success_reply,
)
from intent_platform.application.outbox import (
    ActionOutboxWorker,
    OutboxExecutionError,
    OutboxTickDisposition,
)
from intent_platform.application.reconciliation import (
    ActionReconciler,
    ObservedEffect,
    ReconciliationDecision,
    ReconciliationError,
    ReconciliationOutcome,
)
from intent_platform.application.reply_delivery import build_reply_plan
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import ActionName, ReceiptStatus, RunStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.storage.outbox_codec import outbox_document_payload
from intent_platform.storage.outbox_models import ActionOutboxEntry
from intent_platform.storage.run_codec import run_document_payload
from intent_platform.storage.run_models import RunRecord
from pydantic import ValidationError

from tests.unit.factories import NOW, context
from tests.unit.test_action_pipeline import (
    _active_run as _pipeline_active_run,
)
from tests.unit.test_action_pipeline import (
    _bonus_case,
    _pipeline,
    _understanding,
)
from tests.unit.test_action_pipeline import (
    _context as _acting_context,
)
from tests.unit.test_invariants import Chain, chain
from tests.unit.test_mongo_ingress import _UNIQUE_KEYS, _FakeDatabase
from tests.unit.test_mongo_outbox import _repository
from tests.unit.test_mongo_runs import _business_response

_UNIQUE_KEYS.setdefault(
    "action_commands",
    (("tenant_id", "command_id"), ("tenant_id", "idempotency_key")),
)
_UNIQUE_KEYS.setdefault(
    "execution_receipts",
    (("tenant_id", "receipt_id"), ("tenant_id", "idempotency_key")),
)

SUBJECT = "user-1"
LEASE = timedelta(seconds=30)


class _Activation:
    def __init__(self, state: ActivationState) -> None:
        self.state = state

    def read_activation(self, run_context: RunContext) -> ActivationState:
        return self.state


def _activation(
    *,
    conversation_revision: int = 4,
    subject_revision: int = 7,
    emergency_deny_epoch: int = 2,
    scenario_active: bool = True,
    subject_active: bool = True,
) -> ActivationState:
    return ActivationState(
        tenant_id="tenant-a",
        conversation_id="conversation-1",
        subject_id=SUBJECT,
        conversation_revision=conversation_revision,
        subject_revision=subject_revision,
        emergency_deny_epoch=emergency_deny_epoch,
        scenario_active=scenario_active,
        subject_active=subject_active,
        observed_at=NOW,
    )


def _chain(item: Chain) -> CommandChain:
    return CommandChain(
        verification=item.verification,
        proposal=item.proposal,
        authorization=item.authorization,
        command=item.command,
        evidence=(item.evidence,),
    )


def _active_run(
    *,
    status: RunStatus = RunStatus.AUTHORIZED,
    run_revision: int = 3,
) -> ActiveRunFence:
    return ActiveRunFence(
        tenant_id="tenant-a",
        conversation_id="conversation-1",
        turn_id="turn-1",
        run_id="run-1",
        run_revision=run_revision,
        conversation_revision=4,
        turn_high_watermark=4,
        status=status,
    )


class _TimeoutAfterMutationExecutor:
    """Mutates, then loses its answer — the classic ambiguous outcome."""

    def __init__(self, inner: RequestBonusExecutor) -> None:
        self._inner = inner
        self.calls = 0

    def execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt:
        self.calls += 1
        completed = self._inner.execute(command, now=now)
        return completed.model_copy(
            update={
                "status": ReceiptStatus.AMBIGUOUS,
                "reconciliation_required": True,
                "result_code": "executor_timed_out_after_write",
            }
        )


class _RetryableAfterMutationExecutor:
    """Lose the first completed result so the exact mutation must be replayed."""

    def __init__(self, inner: RequestBonusExecutor) -> None:
        self._inner = inner
        self.calls = 0

    def execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt:
        self.calls += 1
        receipt = self._inner.execute(command, now=now)
        if self.calls == 1:
            raise OutboxExecutionError("worker lost the completed executor response")
        return receipt


class _Replies:
    def __init__(self) -> None:
        self.calls = 0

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
        del idempotency_key, language, text, command_fingerprint, deadline_at
        self.calls += 1
        return ConversationMutation(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            applied=True,
            before_revision=expected_revision,
            after_revision=expected_revision + 1,
            message_id=f"reply-{self.calls}",
            sequence=self.calls,
            committed_at=now,
        )


class _RoutingExecutor:
    def __init__(
        self,
        bonus: RequestBonusExecutor,
        reply: StoreReplyExecutor,
    ) -> None:
        self._bonus = bonus
        self._reply = reply

    def execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt:
        if command.action == ActionName.REQUEST_BONUS:
            return self._bonus.execute(command, now=now)
        if command.action == ActionName.STORE_REPLY:
            return self._reply.execute(command, now=now)
        raise AssertionError(f"unexpected race-test action: {command.action.value}")


class _Probe:
    def __init__(self, roles: InMemorySubjectRoles) -> None:
        self._roles = roles

    def observe_effect(self, command: ActionCommand, *, now: datetime) -> ObservedEffect:
        present = BONUS_REQUEST_ROLE in self._roles.roles_of(
            tenant_id="tenant-a",
            subject_id=SUBJECT,
        )
        return ObservedEffect(
            tenant_id="tenant-a",
            subject_revision=8 if present else 7,
            conversation_revision=4,
            effect_present=present,
            observed_at=now,
        )


class _Harness:
    """The whole action path: commit boundary -> durable outbox -> executor."""

    def __init__(self, *, roles: tuple[str, ...] = ("player",)) -> None:
        self.item = chain()
        self.chain = _chain(self.item)
        self.context = context()
        self.action_context = _acting_context()
        verification, evidence = _bonus_case()
        action_outcome = _pipeline().run(
            self.action_context,
            verification,
            evidence,
            understanding=_understanding(context=self.action_context),
            active_run=_pipeline_active_run(),
            now=NOW,
        )
        assert action_outcome.command is not None
        self.action_command = action_outcome.command
        self.action_fence = action_outcome.run_fence
        self.reply_plan = build_reply_plan(
            self.action_context,
            _business_response(
                self.action_context,
                action=self.action_command.action,
            ),
            self.action_command.action,
            NOW,
        )
        self.database = _FakeDatabase()
        self.database["conversations"].insert_one(
            {
                "tenant_id": self.action_context.tenant_id,
                "conversation_id": self.action_context.conversation_id,
                "user_id": self.action_context.subject_id,
                "preferred_language": "pl",
                "revision": self.action_context.conversation_revision,
                "last_message_sequence": self.action_context.conversation_revision,
                "delivery_proof_epoch": 0,
                "requires_operator": False,
                "created_at": NOW - timedelta(minutes=1),
                "updated_at": NOW,
            }
        )
        self.outbox = _repository(self.database)
        self.roles = InMemorySubjectRoles()
        self.roles.seed(
            tenant_id="tenant-a",
            subject_id=SUBJECT,
            roles=roles,
            revision=7,
        )
        bonus_binding = next(
            binding
            for binding in self.action_context.dependency_lock.action_bindings
            if binding.action == ActionName.REQUEST_BONUS
        )
        self.executor = RequestBonusExecutor(
            roles=self.roles,
            binding=bonus_binding,
        )
        reply_binding = next(
            binding
            for binding in self.action_context.dependency_lock.action_bindings
            if binding.action == ActionName.STORE_REPLY
        )
        self.replies = _Replies()
        self.routing_executor = _RoutingExecutor(
            self.executor,
            StoreReplyExecutor(
                replies=self.replies,
                binding=reply_binding,
            ),
        )

    def commit(self, activation: ActivationState, **kwargs: object) -> object:
        gate = ActionCommitGate(activation=_Activation(activation))
        return gate.commit(
            self.context,
            self.chain,
            active_run=kwargs.get("active_run") or _active_run(),  # type: ignore[arg-type]
            now=NOW,
        )

    def enqueue(self) -> None:
        if self.database["action_commands"].documents:
            return
        self.database["runs"].insert_one(
            run_document_payload(
                RunRecord(
                    tenant_id=self.action_context.tenant_id,
                    run_id=self.action_context.run_id,
                    conversation_id=self.action_context.conversation_id,
                    turn_id=self.action_context.turn_id,
                    context=self.action_context,
                    fence=self.action_fence,
                    reason_code="commit_fence_intact",
                    command=self.action_command,
                    reply_plan=self.reply_plan,
                    created_at=NOW,
                )
            )
        )
        self.database["action_commands"].insert_one(
            outbox_document_payload(
                ActionOutboxEntry(
                    tenant_id="tenant-a",
                    run_id="run-1",
                    command_id=self.action_command.command_id,
                    idempotency_key=self.action_command.idempotency_key,
                    command=self.action_command,
                    available_at=NOW,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        )

    def worker(self, executor: object | None = None) -> ActionOutboxWorker:
        return ActionOutboxWorker(
            self.outbox,
            executor or self.routing_executor,  # type: ignore[arg-type]
            worker_id="worker-1",
            lease_duration=LEASE,
        )

    def bonus_roles(self) -> tuple[str, ...]:
        return self.roles.roles_of(tenant_id="tenant-a", subject_id=SUBJECT)

    def bonus_count(self) -> int:
        return self.bonus_roles().count(BONUS_REQUEST_ROLE)


class DuplicateDeliveryTests(unittest.TestCase):
    def test_a_redelivered_command_mutates_exactly_once(self) -> None:
        harness = _Harness()
        harness.enqueue()
        flaky = _RetryableAfterMutationExecutor(harness.executor)
        worker = harness.worker(flaky)

        first = worker.process_once(NOW)
        second = worker.process_once(NOW + timedelta(seconds=1))

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, first.disposition)
        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, second.disposition)
        self.assertEqual(2, flaky.calls)
        self.assertEqual(1, harness.bonus_count())
        self.assertEqual(1, len(harness.database["execution_receipts"].documents))

    def test_a_second_enqueue_of_the_same_command_adds_no_second_row(self) -> None:
        harness = _Harness()
        harness.enqueue()
        harness.enqueue()

        self.assertEqual(1, len(harness.database["action_commands"].documents))

        business = harness.worker().process_once(NOW)
        delivery = harness.worker().process_once(NOW + timedelta(seconds=1))
        idle = harness.worker().process_once(NOW + timedelta(seconds=2))

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, business.disposition)
        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, delivery.disposition)
        self.assertEqual(OutboxTickDisposition.IDLE, idle.disposition)
        self.assertEqual(1, harness.bonus_count())
        self.assertEqual(1, harness.replies.calls)

    def test_two_workers_racing_one_command_mutate_once(self) -> None:
        harness = _Harness()
        harness.enqueue()

        first = harness.worker().process_once(NOW)
        second = ActionOutboxWorker(
            harness.outbox,
            harness.routing_executor,
            worker_id="worker-2",
            lease_duration=LEASE,
        ).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, first.disposition)
        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, second.disposition)
        self.assertEqual(1, harness.bonus_count())
        self.assertEqual(1, harness.replies.calls)


class SupersedeBeforeCommitTests(unittest.TestCase):
    def test_a_late_fragment_before_the_boundary_produces_no_command(self) -> None:
        harness = _Harness()

        decision = harness.commit(_activation(conversation_revision=5))

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)  # type: ignore[union-attr]
        self.assertEqual("conversation_moved_past_the_turn", decision.reason_code)  # type: ignore[union-attr]
        self.assertIsNone(decision.commit)  # type: ignore[union-attr]
        # Nothing was enqueued, so nothing can ever execute.
        self.assertEqual(0, len(harness.database["action_commands"].documents))
        self.assertEqual(0, harness.bonus_count())

    def test_a_committed_run_is_no_longer_superseded_by_a_late_fragment(self) -> None:
        harness = _Harness()

        decision = harness.commit(_activation())

        self.assertEqual(ActionCommitDisposition.COMMITTED, decision.disposition)  # type: ignore[union-attr]
        assert decision.committed_fence is not None  # type: ignore[union-attr]
        self.assertIsNotNone(decision.committed_fence.action_commit)  # type: ignore[union-attr]


class EmergencyRevokeTests(unittest.TestCase):
    def test_a_revoke_between_authorization_and_commit_stops_the_mutation(self) -> None:
        harness = _Harness()

        decision = harness.commit(_activation(emergency_deny_epoch=3))

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)  # type: ignore[union-attr]
        self.assertEqual("emergency_deny_epoch_changed", decision.reason_code)  # type: ignore[union-attr]
        self.assertEqual(0, harness.bonus_count())

    def test_a_deactivated_subject_stops_the_mutation(self) -> None:
        harness = _Harness()

        decision = harness.commit(_activation(subject_active=False))

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)  # type: ignore[union-attr]
        self.assertEqual(0, harness.bonus_count())

    def test_a_stale_subject_revision_stops_the_mutation_at_the_executor_too(self) -> None:
        harness = _Harness()
        harness.roles.seed(
            tenant_id="tenant-a",
            subject_id=SUBJECT,
            roles=("player",),
            revision=9,
        )
        harness.enqueue()

        outcome = harness.worker().process_once(NOW)

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, outcome.disposition)
        self.assertEqual(ReceiptStatus.REJECTED_STALE, outcome.receipt_status)
        self.assertEqual(0, harness.bonus_count())


class AmbiguityAndReconciliationTests(unittest.TestCase):
    def test_a_timeout_after_mutation_is_never_retried(self) -> None:
        harness = _Harness()
        harness.enqueue()
        flaky = _TimeoutAfterMutationExecutor(harness.executor)
        worker = harness.worker(flaky)

        outcome = worker.process_once(NOW)
        later = worker.process_once(NOW + timedelta(minutes=1))

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, outcome.disposition)
        self.assertEqual(ReceiptStatus.AMBIGUOUS, outcome.receipt_status)
        self.assertTrue(outcome.reconciliation_required)
        self.assertEqual(OutboxTickDisposition.IDLE, later.disposition)
        self.assertEqual(1, flaky.calls)
        self.assertEqual(1, harness.bonus_count())

    def test_reconciliation_confirms_a_mutation_that_did_land(self) -> None:
        harness = _Harness()
        harness.enqueue()
        flaky = _TimeoutAfterMutationExecutor(harness.executor)
        harness.worker(flaky).process_once(NOW)
        receipt = harness.outbox.find_receipt(
            idempotency_key=harness.action_command.idempotency_key
        )
        assert receipt is not None

        decision = ActionReconciler(probe=_Probe(harness.roles)).reconcile(
            harness.action_command,
            receipt,
            now=NOW + timedelta(seconds=5),
        )

        self.assertEqual(ReconciliationOutcome.MUTATION_CONFIRMED, decision.outcome)
        self.assertTrue(decision.success_reply_allowed)
        self.assertEqual(8, decision.observed_subject_revision)
        self.assertEqual(1, harness.bonus_count())

    def test_reconciliation_reports_a_mutation_that_never_landed(self) -> None:
        harness = _Harness()
        ambiguous = _receipt_for(harness.item, ReceiptStatus.AMBIGUOUS)

        decision = ActionReconciler(probe=_Probe(harness.roles)).reconcile(
            harness.item.command,
            ambiguous,
            now=NOW,
        )

        self.assertEqual(ReconciliationOutcome.MUTATION_ABSENT, decision.outcome)
        self.assertFalse(decision.success_reply_allowed)

    def test_an_ambiguous_receipt_can_never_claim_success_before_reconciliation(self) -> None:
        harness = _Harness()
        ambiguous = _receipt_for(harness.item, ReceiptStatus.AMBIGUOUS)

        reply = decide_success_reply(
            harness.context,
            harness.chain,
            ambiguous,
            now=NOW,
            current_conversation_revision=4,
            current_subject_revision=7,
            current_emergency_deny_epoch=2,
        )

        self.assertFalse(reply.allowed)
        self.assertEqual("receipt_did_not_complete", reply.reason_code)


class _FixedProbe:
    def __init__(self, effect: ObservedEffect) -> None:
        self._effect = effect

    def observe_effect(self, command: ActionCommand, *, now: datetime) -> ObservedEffect:
        return self._effect


def _observed(
    *,
    effect_present: bool,
    subject_revision: int = 7,
    conversation_revision: int = 4,
    tenant_id: str = "tenant-a",
) -> ObservedEffect:
    return ObservedEffect(
        tenant_id=tenant_id,
        subject_revision=subject_revision,
        conversation_revision=conversation_revision,
        effect_present=effect_present,
        observed_at=NOW,
    )


class ReconciliationContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.item = chain()

    def _reconcile(self, effect: ObservedEffect):
        return ActionReconciler(probe=_FixedProbe(effect)).reconcile(
            self.item.command,
            _receipt_for(self.item, ReceiptStatus.AMBIGUOUS),
            now=NOW,
        )

    def test_an_effect_at_an_unexpected_revision_stays_ambiguous(self) -> None:
        decision = self._reconcile(_observed(effect_present=True, subject_revision=12))

        self.assertEqual(ReconciliationOutcome.STILL_AMBIGUOUS, decision.outcome)
        self.assertEqual("effect_present_at_unexpected_revision", decision.reason_code)
        self.assertFalse(decision.success_reply_allowed)

    def test_a_missing_effect_at_a_moved_revision_stays_ambiguous(self) -> None:
        decision = self._reconcile(_observed(effect_present=False, subject_revision=12))

        self.assertEqual(ReconciliationOutcome.STILL_AMBIGUOUS, decision.outcome)
        self.assertEqual("effect_absent_at_moved_revision", decision.reason_code)

    def test_reconciliation_refuses_anything_but_an_ambiguous_receipt(self) -> None:
        for status in (ReceiptStatus.COMPLETED, ReceiptStatus.FAILED):
            with self.subTest(status=status), self.assertRaises(ReconciliationError):
                ActionReconciler(probe=_FixedProbe(_observed(effect_present=True))).reconcile(
                    self.item.command,
                    _receipt_for(self.item, status),
                    now=NOW,
                )

    def test_reconciliation_refuses_a_receipt_for_another_command(self) -> None:
        other = self.item.command.model_copy(update={"command_id": "command-9"})

        with self.assertRaises(ReconciliationError):
            ActionReconciler(probe=_FixedProbe(_observed(effect_present=True))).reconcile(
                other,
                _receipt_for(self.item, ReceiptStatus.AMBIGUOUS),
                now=NOW,
            )

    def test_a_probe_crossing_the_tenant_fails_closed(self) -> None:
        with self.assertRaises(ReconciliationError):
            self._reconcile(_observed(effect_present=True, tenant_id="tenant-b"))

    def test_a_naive_clock_is_refused(self) -> None:
        with self.assertRaises(ReconciliationError):
            ActionReconciler(probe=_FixedProbe(_observed(effect_present=True))).reconcile(
                self.item.command,
                _receipt_for(self.item, ReceiptStatus.AMBIGUOUS),
                now=NOW.replace(tzinfo=None),
            )

    def test_only_a_confirmed_mutation_may_release_a_success_reply(self) -> None:
        with self.assertRaises(ValidationError):
            ReconciliationDecision(
                outcome=ReconciliationOutcome.STILL_AMBIGUOUS,
                reason_code="effect_present_at_unexpected_revision",
                tenant_id="tenant-a",
                command_id="command-1",
                receipt_id="receipt-1",
                observed_subject_revision=7,
                observed_conversation_revision=4,
                success_reply_allowed=True,
            )


def _receipt_for(item: Chain, status: ReceiptStatus) -> ExecutionReceipt:
    from tests.unit.test_invariants import receipt_for

    return receipt_for(
        item.command,
        status=status,
        after_revision=8 if status == ReceiptStatus.COMPLETED else 7,
    )


if __name__ == "__main__":
    unittest.main()
