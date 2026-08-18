from __future__ import annotations

import unittest
from datetime import timedelta

from intent_platform.application.action_commit import (
    ActionCommitDecision,
    ActionCommitDisposition,
    ActionCommitError,
    ActionCommitGate,
    ActivationState,
    CommandChain,
)
from intent_platform.domain.assembly import ActionCommitBoundary, ActiveRunFence
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import RevisionFence
from intent_platform.domain.enums import IntentId, RunStatus
from pydantic import ValidationError

from tests.unit.factories import NOW, context
from tests.unit.test_invariants import Chain, chain


class _Activation:
    def __init__(self, state: ActivationState) -> None:
        self._state = state
        self.reads = 0

    def read_activation(self, context: RunContext) -> ActivationState:
        self.reads += 1
        return self._state


def _activation(
    *,
    conversation_revision: int = 4,
    subject_revision: int = 7,
    emergency_deny_epoch: int = 2,
    scenario_active: bool = True,
    subject_active: bool = True,
    tenant_id: str = "tenant-a",
    subject_id: str = "user-1",
) -> ActivationState:
    return ActivationState(
        tenant_id=tenant_id,
        conversation_id="conversation-1",
        subject_id=subject_id,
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
    action_commit: ActionCommitBoundary | None = None,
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
        action_commit=action_commit,
    )


def _commit(*, command_id: str = "command-1") -> ActionCommitBoundary:
    return ActionCommitBoundary(
        tenant_id="tenant-a",
        conversation_id="conversation-1",
        turn_id="turn-1",
        run_id="run-1",
        action_commit_id="commit-existing",
        command_id=command_id,
        run_revision=4,
        conversation_revision=4,
        turn_high_watermark=4,
        committed_at=NOW - timedelta(seconds=1),
    )


class ActionCommitBoundaryTests(unittest.TestCase):
    def commit(
        self,
        *,
        activation: ActivationState | None = None,
        active_run: ActiveRunFence | None = None,
        item: Chain | None = None,
    ) -> ActionCommitDecision:
        gate = ActionCommitGate(
            activation=_Activation(activation if activation is not None else _activation())
        )
        return gate.commit(
            context(),
            _chain(item if item is not None else chain()),
            active_run=active_run if active_run is not None else _active_run(),
            now=NOW,
        )

    def test_intact_fence_mints_a_commit_boundary(self) -> None:
        decision = self.commit()

        self.assertEqual(ActionCommitDisposition.COMMITTED, decision.disposition)
        self.assertEqual("commit_fence_intact", decision.reason_code)
        assert decision.commit is not None and decision.committed_fence is not None
        self.assertEqual("command-1", decision.commit.command_id)
        self.assertEqual(4, decision.commit.conversation_revision)
        self.assertEqual(4, decision.commit.turn_high_watermark)
        self.assertEqual(NOW, decision.commit.committed_at)
        self.assertEqual(4, decision.commit.run_revision)
        self.assertEqual(RunStatus.COMMAND_READY, decision.committed_fence.status)
        self.assertEqual(decision.commit, decision.committed_fence.action_commit)

    def test_a_late_fragment_before_the_boundary_creates_no_mutation(self) -> None:
        decision = self.commit(activation=_activation(conversation_revision=5))

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)
        self.assertEqual("conversation_moved_past_the_turn", decision.reason_code)
        self.assertIsNone(decision.commit)
        self.assertIsNone(decision.committed_fence)

    def test_stale_subject_revision_creates_no_mutation(self) -> None:
        decision = self.commit(activation=_activation(subject_revision=8))

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)
        self.assertEqual("subject_revision_is_stale", decision.reason_code)
        self.assertIsNone(decision.commit)

    def test_emergency_revoke_after_authorization_stops_the_action(self) -> None:
        decision = self.commit(activation=_activation(emergency_deny_epoch=3))

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)
        self.assertEqual("emergency_deny_epoch_changed", decision.reason_code)
        self.assertIsNone(decision.commit)

    def test_deactivation_between_authorization_and_commit_stops_the_action(self) -> None:
        cases = {
            "scenario_is_no_longer_active": _activation(scenario_active=False),
            "subject_is_no_longer_active": _activation(subject_active=False),
        }
        for reason_code, activation in cases.items():
            with self.subTest(reason_code=reason_code):
                decision = self.commit(activation=activation)

                self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)
                self.assertEqual(reason_code, decision.reason_code)
                self.assertIsNone(decision.commit)

    def test_a_command_fence_disagreeing_with_the_run_is_refused(self) -> None:
        item = chain()
        drifted = item.command.revision_fence.model_copy(
            update={"expected_conversation_revision": 9}
        )
        forged = item.command.model_copy(update={"revision_fence": drifted})

        decision = self.commit(item=item._replace(command=forged))

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)
        self.assertEqual("conversation_revision_is_stale", decision.reason_code)

    def test_only_an_authorized_run_may_reach_the_boundary(self) -> None:
        for status in (RunStatus.RETRIEVING, RunStatus.PROPOSED, RunStatus.VERIFIED):
            with self.subTest(status=status):
                decision = self.commit(active_run=_active_run(status=status))

                self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)
                self.assertEqual("run_is_not_authorized_to_commit", decision.reason_code)

    def test_an_invalid_chain_refuses_instead_of_raising(self) -> None:
        item = chain()
        forged = item.proposal.model_copy(update={"intent_id": IntentId.PROMOTIONS})

        decision = self.commit(item=item._replace(proposal=forged))

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)
        self.assertEqual("execution_chain_is_invalid", decision.reason_code)
        self.assertIsNone(decision.commit)

    def test_a_replayed_command_reuses_its_existing_boundary(self) -> None:
        existing = _commit()
        activation = _Activation(_activation())
        gate = ActionCommitGate(activation=activation)

        decision = gate.commit(
            context(),
            _chain(chain()),
            active_run=_active_run(
                status=RunStatus.COMMAND_READY,
                run_revision=4,
                action_commit=existing,
            ),
            now=NOW,
        )

        self.assertEqual(ActionCommitDisposition.COMMITTED, decision.disposition)
        self.assertEqual("action_commit_replayed", decision.reason_code)
        self.assertEqual(existing, decision.commit)
        self.assertEqual(0, activation.reads)

    def test_a_replay_never_rewinds_a_run_that_is_already_executing(self) -> None:
        existing = _commit()

        decision = self.commit(
            active_run=_active_run(
                status=RunStatus.EXECUTING,
                run_revision=4,
                action_commit=existing,
            )
        )

        self.assertEqual(ActionCommitDisposition.COMMITTED, decision.disposition)
        assert decision.committed_fence is not None
        self.assertEqual(RunStatus.EXECUTING, decision.committed_fence.status)

    def test_a_second_command_cannot_commit_over_the_first(self) -> None:
        decision = self.commit(
            active_run=_active_run(
                status=RunStatus.COMMAND_READY,
                run_revision=4,
                action_commit=_commit(command_id="command-2"),
            )
        )

        self.assertEqual(ActionCommitDisposition.REFUSED, decision.disposition)
        self.assertEqual("run_already_committed_another_action", decision.reason_code)
        self.assertIsNone(decision.commit)

    def test_one_action_per_turn_is_enforced_by_the_boundary(self) -> None:
        first = self.commit()
        assert first.committed_fence is not None

        second = self.commit(
            active_run=first.committed_fence.model_copy(
                update={"status": RunStatus.EXECUTING}
            ),
            item=chain()._replace(
                command=chain().command.model_copy(update={"command_id": "command-9"})
            ),
        )

        self.assertEqual(ActionCommitDisposition.REFUSED, second.disposition)
        self.assertEqual("run_already_committed_another_action", second.reason_code)


class ActionCommitContractTests(unittest.TestCase):
    def test_contradictory_inputs_raise_rather_than_decide(self) -> None:
        gate = ActionCommitGate(activation=_Activation(_activation()))
        item = _chain(chain())

        with self.assertRaises(ActionCommitError):
            gate.commit(
                context(),
                item,
                active_run=_active_run(),
                now=NOW.replace(tzinfo=None),
            )
        with self.assertRaises(ActionCommitError):
            gate.commit(
                context(),
                item,
                active_run=_active_run().model_copy(update={"run_id": "run-2"}),
                now=NOW,
            )

    def test_activation_crossing_the_run_scope_raises(self) -> None:
        gate = ActionCommitGate(
            activation=_Activation(_activation(subject_id="user-2"))
        )

        with self.assertRaises(ActionCommitError):
            gate.commit(
                context(),
                _chain(chain()),
                active_run=_active_run(),
                now=NOW,
            )

    def test_a_refused_decision_can_never_carry_a_boundary(self) -> None:
        with self.assertRaises(ValidationError):
            ActionCommitDecision(
                disposition=ActionCommitDisposition.REFUSED,
                reason_code="conversation_revision_is_stale",
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                turn_id="turn-1",
                run_id="run-1",
                commit=_commit(),
            )

    def test_a_committed_decision_requires_a_committed_fence(self) -> None:
        with self.assertRaises(ValidationError):
            ActionCommitDecision(
                disposition=ActionCommitDisposition.COMMITTED,
                reason_code="commit_fence_intact",
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                turn_id="turn-1",
                run_id="run-1",
                commit=_commit(),
            )
        with self.assertRaises(ValidationError):
            ActionCommitDecision(
                disposition=ActionCommitDisposition.COMMITTED,
                reason_code="commit_fence_intact",
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                turn_id="turn-1",
                run_id="run-1",
                commit=_commit(),
                committed_fence=_active_run(
                    status=RunStatus.COMMAND_READY,
                    run_revision=4,
                    action_commit=_commit(command_id="command-2"),
                ),
            )

    def test_activation_state_is_strict_about_its_revisions(self) -> None:
        with self.assertRaises(ValidationError):
            _activation(conversation_revision=0)
        with self.assertRaises(ValidationError):
            _activation(subject_revision=-1)
        with self.assertRaises(ValidationError):
            _activation(emergency_deny_epoch=-1)

    def test_a_fence_outside_its_own_run_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            RevisionFence(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                expected_conversation_revision=0,
                subject_id="user-1",
                expected_subject_revision=7,
            )


if __name__ == "__main__":
    unittest.main()
