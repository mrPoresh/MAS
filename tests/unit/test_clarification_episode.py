from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.domain import (
    ClarificationEpisodeState,
    ClarificationEpisodeTransition,
    commit_clarification_transition,
    commit_resolution_transition,
)
from intent_platform.domain.assembly import AssemblyRevisionConflict
from intent_platform.domain.enums import (
    ClarificationEpisodeStatus,
    ClarificationOutcome,
    ClarificationQuestionType,
    ClarificationTransitionDisposition,
    RunStatus,
)
from pydantic import ValidationError

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)


class ClarificationEpisodeStateTests(unittest.TestCase):
    def test_idle_state_retains_the_last_committed_revision_watermark(self) -> None:
        state = ClarificationEpisodeState(last_counted_revision=7)

        self.assertEqual(ClarificationEpisodeStatus.IDLE, state.status)
        self.assertEqual(0, state.consecutive_unresolved_turns)
        self.assertEqual(7, state.last_counted_revision)
        self.assertIsNone(state.episode_id)
        self.assertIsNone(state.last_question_type)
        self.assertIsNone(state.started_at)

    def test_active_and_handoff_states_reject_contradictory_attempt_metadata(self) -> None:
        cases = (
            {
                "episode_id": "clarification-1",
                "consecutive_unresolved_turns": 1,
                "last_counted_revision": 1,
                "last_question_type": ClarificationQuestionType.SPECIFIC_DETAILS,
                "started_at": NOW,
                "status": ClarificationEpisodeStatus.ACTIVE,
            },
            {
                "episode_id": "clarification-1",
                "consecutive_unresolved_turns": 2,
                "last_counted_revision": 2,
                "last_question_type": ClarificationQuestionType.SPECIFIC_DETAILS,
                "started_at": NOW,
                "status": ClarificationEpisodeStatus.HANDOFF_COMMITTED,
            },
        )

        for values in cases:
            with self.subTest(values=values), self.assertRaises(ValidationError):
                ClarificationEpisodeState(**values)


class ClarificationEpisodeTransitionTests(unittest.TestCase):
    def test_attempts_one_two_and_three_form_one_deterministic_episode(self) -> None:
        idle = ClarificationEpisodeState(last_counted_revision=1)
        first_decision, first = commit_clarification_transition(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-2",
            counted_revision=2,
            current=idle,
            started_at=NOW,
        )
        repeated_decision, repeated = commit_clarification_transition(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-2",
            counted_revision=2,
            current=idle,
            started_at=NOW,
        )
        second_decision, second = commit_clarification_transition(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-3",
            counted_revision=3,
            current=first.after,
            started_at=NOW + timedelta(seconds=1),
        )
        third_decision, third = commit_clarification_transition(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-4",
            counted_revision=4,
            current=second.after,
            started_at=NOW + timedelta(seconds=2),
        )

        self.assertEqual(first_decision, repeated_decision)
        self.assertEqual(first, repeated)
        self.assertEqual(ClarificationOutcome.CLARIFY, first_decision.outcome)
        self.assertEqual(RunStatus.NEEDS_CLARIFICATION, first_decision.target_status)
        self.assertEqual(1, first.after.consecutive_unresolved_turns)
        self.assertEqual(
            ClarificationQuestionType.REPHRASE,
            first.after.last_question_type,
        )
        self.assertEqual(2, second.after.consecutive_unresolved_turns)
        self.assertEqual(
            ClarificationQuestionType.SPECIFIC_DETAILS,
            second.after.last_question_type,
        )
        self.assertEqual(first.after.episode_id, second.after.episode_id)
        self.assertEqual(first.after.started_at, second.after.started_at)
        self.assertEqual(ClarificationOutcome.HANDOFF, third_decision.outcome)
        self.assertEqual(RunStatus.HANDOFF, third_decision.target_status)
        self.assertEqual(ClarificationEpisodeStatus.HANDOFF_COMMITTED, third.after.status)
        self.assertEqual(3, third.after.consecutive_unresolved_turns)
        self.assertEqual(first.after.episode_id, third.after.episode_id)

        with self.assertRaises(AssemblyRevisionConflict):
            commit_clarification_transition(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                turn_id="turn-5",
                counted_revision=5,
                current=third.after,
                started_at=NOW + timedelta(seconds=3),
            )

    def test_resolution_closes_the_episode_but_keeps_the_revision_watermark(self) -> None:
        _, first = commit_clarification_transition(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-1",
            counted_revision=1,
            current=ClarificationEpisodeState(),
            started_at=NOW,
        )

        resolution = commit_resolution_transition(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-2",
            counted_revision=2,
            current=first.after,
        )

        self.assertEqual(
            ClarificationTransitionDisposition.RESOLUTION_COMMITTED,
            resolution.disposition,
        )
        self.assertEqual(ClarificationEpisodeStatus.IDLE, resolution.after.status)
        self.assertEqual(2, resolution.after.last_counted_revision)
        self.assertEqual(0, resolution.after.consecutive_unresolved_turns)
        self.assertIsNone(resolution.after.episode_id)
        self.assertIsNone(resolution.after.last_question_type)
        self.assertIsNone(resolution.after.started_at)

    def test_same_or_older_revision_cannot_move_an_episode_twice(self) -> None:
        current = ClarificationEpisodeState(last_counted_revision=3)

        for revision in (2, 3):
            with self.subTest(revision=revision), self.assertRaises(AssemblyRevisionConflict):
                commit_resolution_transition(
                    tenant_id="tenant-a",
                    conversation_id="conversation-1",
                    turn_id="turn-3",
                    counted_revision=revision,
                    current=current,
                )

    def test_transition_cannot_rewrite_an_open_episode_start_time(self) -> None:
        _, first = commit_clarification_transition(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-1",
            counted_revision=1,
            current=ClarificationEpisodeState(),
            started_at=NOW,
        )
        _, second = commit_clarification_transition(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-2",
            counted_revision=2,
            current=first.after,
            started_at=NOW + timedelta(seconds=1),
        )
        rewritten = second.after.model_copy(update={"started_at": NOW + timedelta(seconds=1)})

        with self.assertRaises(ValidationError):
            ClarificationEpisodeTransition(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                turn_id="turn-2",
                counted_revision=2,
                disposition=ClarificationTransitionDisposition.CLARIFICATION_COMMITTED,
                before=first.after,
                after=rewritten,
            )

    def test_transition_inputs_are_strict(self) -> None:
        with self.assertRaises(ValueError):
            commit_clarification_transition(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                turn_id="turn-1",
                counted_revision=1,
                current=ClarificationEpisodeState(),
                started_at=datetime(2026, 8, 24, 12, 0),
            )
        with self.assertRaises(TypeError):
            commit_resolution_transition(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                turn_id="turn-1",
                counted_revision=True,
                current=ClarificationEpisodeState(),
            )


if __name__ == "__main__":
    unittest.main()
