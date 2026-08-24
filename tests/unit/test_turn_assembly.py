from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.domain.assembly import (
    ActionCommitBoundary,
    ActiveRunFence,
    AssemblyClockRegression,
    AssemblyRevisionConflict,
    AssemblyScopeViolation,
    CandidateNotClosed,
    DuplicateMessageConflict,
    LateFragmentViolation,
    RunContinuation,
    TurnCandidate,
    append_message,
    close_candidate_manually,
    evaluate_candidate,
    next_clarification,
    resolve_late_fragment,
    resolve_run_continuation,
    snapshot_candidate,
    start_candidate,
)
from intent_platform.domain.context import MessageRecord
from intent_platform.domain.enums import (
    ClarificationOutcome,
    LateFragmentDisposition,
    MessageAssemblyDisposition,
    RunContinuationDisposition,
    RunStatus,
    TurnAssemblyStatus,
    TurnCloseReason,
)
from intent_platform.domain.limits import ExecutionLimits
from pydantic import ValidationError

BASE = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


def message(
    sequence: int,
    text: str = "hello",
    *,
    tenant_id: str = "tenant-a",
    conversation_id: str = "conversation-1",
    message_id: str | None = None,
    source_event_id: str | None = None,
    received_at: datetime = BASE,
) -> MessageRecord:
    return MessageRecord(
        tenant_id=tenant_id,
        message_id=message_id or f"message-{sequence}",
        conversation_id=conversation_id,
        source_event_id=source_event_id or f"event-{sequence}",
        sequence=sequence,
        text=text,
        received_at=received_at,
    )


def started(
    first: MessageRecord | None = None,
    *,
    observed_at: datetime = BASE,
    limits: ExecutionLimits | None = None,
) -> TurnCandidate:
    result = start_candidate(
        first or message(1),
        turn_id="turn-1",
        observed_at=observed_at,
        limits=limits,
    )
    assert result.candidate is not None
    return result.candidate


class CandidateContractTests(unittest.TestCase):
    def test_start_pins_restart_safe_state_and_deadlines(self) -> None:
        candidate = started(message(7, "first"))

        self.assertEqual(TurnAssemblyStatus.OPEN, candidate.status)
        self.assertEqual(1, candidate.assembly_revision)
        self.assertEqual(7, candidate.conversation_revision)
        self.assertEqual(7, candidate.high_watermark)
        self.assertEqual(("message-7",), tuple(m.message_id for m in candidate.messages))
        self.assertEqual(5, candidate.character_count)
        self.assertEqual(BASE, candidate.first_message_at)
        self.assertEqual(BASE + timedelta(seconds=2), candidate.quiet_due_at)
        self.assertEqual(BASE + timedelta(seconds=8), candidate.hard_due_at)

        restored = TurnCandidate.model_validate_json(candidate.model_dump_json())
        self.assertEqual(candidate, restored)
        self.assertEqual(
            evaluate_candidate(candidate, observed_at=BASE + timedelta(seconds=2)),
            evaluate_candidate(restored, observed_at=BASE + timedelta(seconds=2)),
        )

    def test_contract_rejects_tampered_order_and_character_count(self) -> None:
        candidate = started()
        accepted = append_message(
            candidate,
            message(2, "again"),
            observed_at=BASE + timedelta(seconds=1),
        ).candidate
        assert accepted is not None
        payload = accepted.model_dump(mode="python")
        payload["messages"] = tuple(reversed(accepted.messages))
        with self.assertRaises(ValidationError):
            TurnCandidate.model_validate(payload, strict=True)
        payload = accepted.model_dump(mode="python")
        payload["character_count"] = accepted.character_count - 1
        with self.assertRaises(ValidationError):
            TurnCandidate.model_validate(payload, strict=True)

    def test_naive_injected_clock_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            start_candidate(
                message(1),
                turn_id="turn-1",
                observed_at=datetime(2026, 8, 17, 12, 0),
            )

    def test_candidate_cannot_be_processed_before_first_message_receipt(self) -> None:
        with self.assertRaises(AssemblyClockRegression):
            start_candidate(
                message(1, received_at=BASE + timedelta(seconds=1)),
                turn_id="turn-1",
                observed_at=BASE,
            )

    def test_oversize_first_fragment_has_typed_bounded_outcome(self) -> None:
        result = start_candidate(
            message(1, "12345"),
            turn_id="turn-1",
            observed_at=BASE,
            limits=ExecutionLimits(max_characters=4),
        )
        self.assertEqual(MessageAssemblyDisposition.REJECTED_OVERSIZE, result.disposition)
        self.assertIsNone(result.candidate)
        self.assertEqual("message-1", result.unconsumed_message.message_id)  # type: ignore[union-attr]


class MessageTransitionTests(unittest.TestCase):
    def test_accept_updates_order_revision_watermark_and_quiet_deadline(self) -> None:
        candidate = started(message(20, "one"))
        result = append_message(
            candidate,
            message(21, "two", received_at=BASE + timedelta(seconds=1)),
            observed_at=BASE + timedelta(seconds=1),
        )
        accepted = result.candidate
        assert accepted is not None

        self.assertEqual(MessageAssemblyDisposition.ACCEPTED, result.disposition)
        self.assertEqual(2, accepted.assembly_revision)
        self.assertEqual(21, accepted.conversation_revision)
        self.assertEqual(21, accepted.high_watermark)
        self.assertEqual("one\ntwo", accepted.text)
        self.assertEqual(7, accepted.character_count)
        self.assertEqual(BASE + timedelta(seconds=3), accepted.quiet_due_at)
        self.assertEqual(BASE + timedelta(seconds=8), accepted.hard_due_at)

    def test_exact_duplicate_never_changes_state_even_after_deadline(self) -> None:
        candidate = started()
        result = append_message(
            candidate,
            message(1),
            observed_at=BASE + timedelta(minutes=1),
        )
        self.assertEqual(MessageAssemblyDisposition.DUPLICATE, result.disposition)
        self.assertIs(candidate, result.candidate)
        self.assertEqual(TurnAssemblyStatus.OPEN, result.candidate.status)  # type: ignore[union-attr]

    def test_reused_message_or_source_event_id_with_changed_content_fails(self) -> None:
        candidate = started()
        with self.assertRaises(DuplicateMessageConflict):
            append_message(
                candidate,
                message(2, "changed", message_id="message-1"),
                observed_at=BASE + timedelta(seconds=1),
            )
        with self.assertRaises(DuplicateMessageConflict):
            append_message(
                candidate,
                message(2, source_event_id="event-1"),
                observed_at=BASE + timedelta(seconds=1),
            )

    def test_tenant_and_conversation_fences_fail_closed(self) -> None:
        candidate = started()
        with self.assertRaises(AssemblyScopeViolation):
            append_message(
                candidate,
                message(2, tenant_id="tenant-b"),
                observed_at=BASE + timedelta(seconds=1),
            )
        with self.assertRaises(AssemblyScopeViolation):
            append_message(
                candidate,
                message(2, conversation_id="conversation-2"),
                observed_at=BASE + timedelta(seconds=1),
            )

    def test_revision_replay_and_gap_fail_closed(self) -> None:
        candidate = started(message(4))
        with self.assertRaises(AssemblyRevisionConflict):
            append_message(
                candidate,
                message(4, message_id="different", source_event_id="different"),
                observed_at=BASE + timedelta(seconds=1),
            )
        with self.assertRaises(AssemblyRevisionConflict):
            append_message(
                candidate,
                message(6),
                observed_at=BASE + timedelta(seconds=1),
            )

    def test_processing_before_receipt_or_receipt_regression_fails_closed(self) -> None:
        candidate = started(
            message(1, received_at=BASE + timedelta(seconds=1)),
            observed_at=BASE + timedelta(seconds=1),
        )
        with self.assertRaises(AssemblyClockRegression):
            append_message(
                candidate,
                message(2, received_at=BASE + timedelta(seconds=2)),
                observed_at=BASE + timedelta(seconds=1),
            )
        with self.assertRaises(AssemblyClockRegression):
            append_message(
                candidate,
                message(2, received_at=BASE),
                observed_at=BASE + timedelta(seconds=2),
            )

    def test_arrival_just_before_quiet_boundary_is_accepted(self) -> None:
        candidate = started()
        result = append_message(
            candidate,
            message(
                2,
                received_at=BASE + timedelta(seconds=2, microseconds=-1),
            ),
            observed_at=BASE + timedelta(seconds=2, microseconds=-1),
        )
        accepted = result.candidate
        assert accepted is not None
        self.assertEqual(MessageAssemblyDisposition.ACCEPTED, result.disposition)
        self.assertEqual(TurnAssemblyStatus.OPEN, accepted.status)
        self.assertEqual(
            BASE + timedelta(seconds=4, microseconds=-1), accepted.quiet_due_at
        )

    def test_arrival_at_quiet_boundary_closes_before_consuming(self) -> None:
        candidate = started()
        boundary_message = message(2, received_at=BASE + timedelta(seconds=2))
        result = append_message(
            candidate,
            boundary_message,
            observed_at=BASE + timedelta(seconds=2),
        )
        closed = result.candidate
        assert closed is not None
        self.assertEqual(MessageAssemblyDisposition.ROLLOVER_REQUIRED, result.disposition)
        self.assertEqual(TurnCloseReason.QUIET_WINDOW, closed.close_reason)
        self.assertEqual(BASE + timedelta(seconds=2), closed.closed_at)
        self.assertEqual(("message-1",), tuple(m.message_id for m in closed.messages))
        self.assertEqual(boundary_message, result.unconsumed_message)

    def test_restart_delay_drains_all_pre_boundary_fragments_before_closure(self) -> None:
        candidate = started(observed_at=BASE + timedelta(seconds=10))
        for sequence, seconds in ((2, 0.5), (3, 1)):
            result = append_message(
                candidate,
                message(sequence, received_at=BASE + timedelta(seconds=seconds)),
                observed_at=BASE + timedelta(seconds=10),
            )
            accepted = result.candidate
            assert accepted is not None
            self.assertEqual(MessageAssemblyDisposition.ACCEPTED, result.disposition)
            self.assertEqual(TurnAssemblyStatus.OPEN, accepted.status)
            candidate = accepted

        self.assertEqual(
            ("message-1", "message-2", "message-3"),
            tuple(item.message_id for item in candidate.messages),
        )
        closed = evaluate_candidate(candidate, observed_at=BASE + timedelta(seconds=10))
        self.assertEqual(TurnAssemblyStatus.CLOSED, closed.status)
        self.assertEqual(TurnCloseReason.QUIET_WINDOW, closed.close_reason)
        self.assertEqual(BASE + timedelta(seconds=3), closed.closed_at)

    def test_closed_candidate_does_not_consume_a_new_message(self) -> None:
        candidate = evaluate_candidate(
            started(), observed_at=BASE + timedelta(seconds=2)
        )
        result = append_message(
            candidate,
            message(2),
            observed_at=BASE + timedelta(seconds=3),
        )
        self.assertIs(candidate, result.candidate)
        self.assertEqual(MessageAssemblyDisposition.ROLLOVER_REQUIRED, result.disposition)
        self.assertEqual(message(2), result.unconsumed_message)


class DeadlineAndLimitTests(unittest.TestCase):
    def test_poll_before_deadline_is_a_true_noop(self) -> None:
        candidate = started()
        evaluated = evaluate_candidate(
            candidate, observed_at=BASE + timedelta(seconds=2, microseconds=-1)
        )
        self.assertIs(candidate, evaluated)

    def test_quiet_poll_closes_at_logical_deadline_not_delayed_poll_time(self) -> None:
        candidate = started()
        closed = evaluate_candidate(
            candidate, observed_at=BASE + timedelta(seconds=7)
        )
        self.assertEqual(TurnAssemblyStatus.CLOSED, closed.status)
        self.assertEqual(TurnCloseReason.QUIET_WINDOW, closed.close_reason)
        self.assertEqual(BASE + timedelta(seconds=2), closed.closed_at)
        self.assertEqual(2, closed.assembly_revision)

    def test_hard_window_wins_when_quiet_and_hard_deadlines_are_equal(self) -> None:
        candidate = started()
        for sequence, seconds in ((2, 1), (3, 2.5), (4, 4.4), (5, 6)):
            result = append_message(
                candidate,
                message(sequence, received_at=BASE + timedelta(seconds=seconds)),
                observed_at=BASE + timedelta(seconds=seconds),
            )
            assert result.candidate is not None
            candidate = result.candidate
        self.assertEqual(candidate.quiet_due_at, candidate.hard_due_at)

        closed = evaluate_candidate(
            candidate, observed_at=BASE + timedelta(seconds=8)
        )
        self.assertEqual(TurnCloseReason.HARD_WINDOW, closed.close_reason)
        self.assertEqual(BASE + timedelta(seconds=8), closed.closed_at)

    def test_hard_window_remains_fixed_while_quiet_window_moves(self) -> None:
        candidate = started()
        for sequence, seconds in ((2, 1.5), (3, 3), (4, 4.5), (5, 6), (6, 7)):
            result = append_message(
                candidate,
                message(sequence, received_at=BASE + timedelta(seconds=seconds)),
                observed_at=BASE + timedelta(seconds=seconds),
            )
            assert result.candidate is not None
            candidate = result.candidate
        self.assertEqual(BASE + timedelta(seconds=9), candidate.quiet_due_at)
        closed = evaluate_candidate(
            candidate, observed_at=BASE + timedelta(seconds=8)
        )
        self.assertEqual(TurnCloseReason.HARD_WINDOW, closed.close_reason)

    def test_tenth_message_is_accepted_then_closes_exactly(self) -> None:
        candidate = started()
        for sequence in range(2, 11):
            result = append_message(
                candidate,
                message(sequence, "x"),
                observed_at=BASE + timedelta(milliseconds=sequence),
            )
            assert result.candidate is not None
            candidate = result.candidate
        self.assertEqual(10, len(candidate.messages))
        self.assertEqual(TurnAssemblyStatus.CLOSED, candidate.status)
        self.assertEqual(TurnCloseReason.MESSAGE_LIMIT, candidate.close_reason)
        self.assertEqual("message-10", candidate.boundary_message_id)

    def test_exact_character_limit_accepts_and_closes(self) -> None:
        limits = ExecutionLimits(max_characters=6)
        candidate = started(message(1, "abc"), limits=limits)
        result = append_message(
            candidate,
            message(2, "de"),
            observed_at=BASE + timedelta(seconds=1),
        )
        closed = result.candidate
        assert closed is not None
        self.assertEqual(MessageAssemblyDisposition.ACCEPTED, result.disposition)
        self.assertEqual("abc\nde", closed.text)
        self.assertEqual(6, closed.character_count)
        self.assertEqual(TurnCloseReason.CHARACTER_LIMIT, closed.close_reason)
        self.assertEqual(BASE, closed.closed_at)

    def test_delayed_worker_cannot_change_limit_closure_timestamp(self) -> None:
        limits = ExecutionLimits(max_characters=6)
        candidate = started(message(1, "abc"), limits=limits)
        final_fragment = message(
            2,
            "de",
            received_at=BASE + timedelta(seconds=1),
        )
        immediate = append_message(
            candidate,
            final_fragment,
            observed_at=BASE + timedelta(seconds=1),
        )
        delayed = append_message(
            candidate,
            final_fragment,
            observed_at=BASE + timedelta(seconds=30),
        )
        self.assertEqual(immediate, delayed)
        self.assertEqual(
            BASE + timedelta(seconds=1), immediate.candidate.closed_at  # type: ignore[union-attr]
        )

    def test_character_overflow_closes_bounded_candidate_and_rolls_fragment(self) -> None:
        limits = ExecutionLimits(max_characters=6)
        candidate = started(message(1, "abc"), limits=limits)
        result = append_message(
            candidate,
            message(2, "def"),
            observed_at=BASE + timedelta(seconds=1),
        )
        closed = result.candidate
        assert closed is not None
        self.assertEqual(MessageAssemblyDisposition.ROLLOVER_REQUIRED, result.disposition)
        self.assertEqual(TurnCloseReason.CHARACTER_LIMIT, closed.close_reason)
        self.assertEqual("abc", closed.text)
        self.assertLessEqual(closed.character_count, limits.max_characters)
        self.assertEqual("message-2", closed.boundary_message_id)
        self.assertEqual(message(2, "def"), result.unconsumed_message)

    def test_manual_submit_yields_snapshot_with_ordered_immutable_content(self) -> None:
        candidate = started(message(3, "when payout"))
        appended = append_message(
            candidate,
            message(4, "and bonus?"),
            observed_at=BASE + timedelta(seconds=1),
        ).candidate
        assert appended is not None
        with self.assertRaises(CandidateNotClosed):
            snapshot_candidate(appended)

        closed = close_candidate_manually(
            appended, observed_at=BASE + timedelta(seconds=1, milliseconds=1)
        )
        snapshot = snapshot_candidate(closed)
        self.assertEqual(("message-3", "message-4"), snapshot.message_ids)
        self.assertEqual("when payout\nand bonus?", snapshot.text)
        self.assertEqual(4, snapshot.high_watermark)
        self.assertEqual(4, snapshot.conversation_revision)
        self.assertEqual(TurnCloseReason.MANUAL_SUBMIT, snapshot.close_reason)


class LateFragmentTests(unittest.TestCase):
    def active_run(
        self,
        *,
        status: RunStatus = RunStatus.RETRIEVING,
        action_commit: ActionCommitBoundary | None = None,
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
            action_commit=action_commit,
        )

    def commit(self) -> ActionCommitBoundary:
        return ActionCommitBoundary(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-1",
            run_id="run-1",
            action_commit_id="commit-1",
            command_id="command-1",
            run_revision=4,
            conversation_revision=4,
            turn_high_watermark=4,
            committed_at=BASE + timedelta(seconds=3),
        )

    def test_before_action_commit_late_fragment_supersedes_active_run(self) -> None:
        resolution = resolve_late_fragment(self.active_run(), message(5, "also bonus"))
        self.assertEqual(
            LateFragmentDisposition.SUPERSEDE_ACTIVE_RUN, resolution.disposition
        )
        self.assertEqual("run-1", resolution.superseded_run_id)
        self.assertEqual("late_fragment_before_action_commit", resolution.reason_code)
        self.assertIsNone(resolution.action_commit_id)

    def test_after_action_commit_late_fragment_is_audit_only(self) -> None:
        active = self.active_run(
            status=RunStatus.EXECUTING,
            action_commit=self.commit(),
            run_revision=5,
        )
        resolution = resolve_late_fragment(active, message(5, "also bonus"))
        self.assertEqual(LateFragmentDisposition.AUDIT_ONLY, resolution.disposition)
        self.assertIsNone(resolution.superseded_run_id)
        self.assertEqual("commit-1", resolution.action_commit_id)
        self.assertEqual("late_fragment_after_action_commit", resolution.reason_code)

    def test_completed_committed_run_retains_an_audit_only_fence(self) -> None:
        completed = self.active_run(
            status=RunStatus.COMPLETED,
            action_commit=self.commit(),
            run_revision=6,
        )
        resolution = resolve_late_fragment(completed, message(5, "late"))
        self.assertEqual(LateFragmentDisposition.AUDIT_ONLY, resolution.disposition)
        self.assertEqual("commit-1", resolution.action_commit_id)

    def test_terminal_uncommitted_run_is_not_an_active_supersession_target(self) -> None:
        terminal = self.active_run(status=RunStatus.NEEDS_CLARIFICATION)

        with self.assertRaises(LateFragmentViolation):
            resolve_late_fragment(terminal, message(5, "late"))

    def test_command_ready_or_later_requires_explicit_commit_boundary(self) -> None:
        for status in (
            RunStatus.COMMAND_READY,
            RunStatus.EXECUTING,
            RunStatus.RECONCILING,
        ):
            with self.subTest(status=status), self.assertRaises(ValidationError):
                self.active_run(status=status)

    def test_commit_and_active_run_scope_revision_fences_are_strict(self) -> None:
        wrong_scope = self.commit().model_copy(update={"tenant_id": "tenant-b"})
        with self.assertRaises(ValidationError):
            self.active_run(
                status=RunStatus.EXECUTING,
                action_commit=wrong_scope,
                run_revision=5,
            )
        with self.assertRaises(ValidationError):
            self.active_run(
                status=RunStatus.EXECUTING,
                action_commit=self.commit(),
                run_revision=3,
            )

    def test_non_late_or_cross_scope_fragment_fails_closed(self) -> None:
        active = self.active_run()
        with self.assertRaises(LateFragmentViolation):
            resolve_late_fragment(active, message(4, message_id="other"))
        with self.assertRaises(AssemblyScopeViolation):
            resolve_late_fragment(active, message(5, tenant_id="tenant-b"))
        with self.assertRaises(AssemblyScopeViolation):
            resolve_late_fragment(active, message(5, conversation_id="conversation-2"))


class RunContinuationTests(unittest.TestCase):
    def active_run(
        self,
        *,
        status: RunStatus = RunStatus.RETRIEVING,
        action_commit: ActionCommitBoundary | None = None,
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
            action_commit=action_commit,
        )

    def commit(self) -> ActionCommitBoundary:
        return ActionCommitBoundary(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            turn_id="turn-1",
            run_id="run-1",
            action_commit_id="commit-1",
            command_id="command-1",
            run_revision=4,
            conversation_revision=4,
            turn_high_watermark=4,
            committed_at=BASE + timedelta(seconds=3),
        )

    def test_intact_revision_fence_continues_its_own_run(self) -> None:
        continuation = resolve_run_continuation(
            self.active_run(),
            observed_conversation_revision=4,
        )

        self.assertEqual(RunContinuationDisposition.CONTINUE, continuation.disposition)
        self.assertEqual("revision_fence_intact", continuation.reason_code)
        self.assertIsNone(continuation.action_commit_id)
        self.assertEqual("run-1", continuation.run_id)

    def test_moved_revision_before_action_commit_supersedes_the_run(self) -> None:
        continuation = resolve_run_continuation(
            self.active_run(),
            observed_conversation_revision=5,
        )

        self.assertEqual(
            RunContinuationDisposition.SUPERSEDE_ACTIVE_RUN, continuation.disposition
        )
        self.assertEqual("late_fragment_before_action_commit", continuation.reason_code)
        self.assertIsNone(continuation.action_commit_id)

    def test_moved_revision_after_action_commit_is_audit_only(self) -> None:
        active = self.active_run(
            status=RunStatus.EXECUTING,
            action_commit=self.commit(),
            run_revision=5,
        )

        continuation = resolve_run_continuation(
            active,
            observed_conversation_revision=9,
        )

        self.assertEqual(RunContinuationDisposition.AUDIT_ONLY, continuation.disposition)
        self.assertEqual("late_fragment_after_action_commit", continuation.reason_code)
        self.assertEqual("commit-1", continuation.action_commit_id)

    def test_terminal_uncommitted_run_cannot_be_superseded(self) -> None:
        terminal = self.active_run(status=RunStatus.NEEDS_CLARIFICATION)

        with self.assertRaises(AssemblyRevisionConflict):
            resolve_run_continuation(
                terminal,
                observed_conversation_revision=5,
            )

    def test_moved_committed_terminal_run_remains_audit_only(self) -> None:
        terminal = self.active_run(
            status=RunStatus.COMPLETED,
            action_commit=self.commit(),
            run_revision=6,
        )

        continuation = resolve_run_continuation(
            terminal,
            observed_conversation_revision=5,
        )

        self.assertEqual(RunContinuationDisposition.AUDIT_ONLY, continuation.disposition)
        self.assertEqual("commit-1", continuation.action_commit_id)

    def test_revision_below_the_turn_watermark_fails_closed(self) -> None:
        with self.assertRaises(AssemblyRevisionConflict):
            resolve_run_continuation(
                self.active_run(),
                observed_conversation_revision=3,
            )

    def test_non_integer_observed_revision_is_rejected(self) -> None:
        for observed in (True, 4.0, "4"):
            with self.subTest(observed=observed), self.assertRaises(TypeError):
                resolve_run_continuation(
                    self.active_run(),
                    observed_conversation_revision=observed,  # type: ignore[arg-type]
                )

    def test_continuation_contract_rejects_inconsistent_dispositions(self) -> None:
        base = dict(
            tenant_id="tenant-a",
            conversation_id="conversation-1",
            run_id="run-1",
            turn_high_watermark=4,
        )
        # A moved conversation cannot keep running its earlier run.
        with self.assertRaises(ValidationError):
            RunContinuation(
                **base,
                observed_conversation_revision=5,
                disposition=RunContinuationDisposition.CONTINUE,
                reason_code="revision_fence_intact",
            )
        # An intact fence cannot end its own run.
        with self.assertRaises(ValidationError):
            RunContinuation(
                **base,
                observed_conversation_revision=4,
                disposition=RunContinuationDisposition.SUPERSEDE_ACTIVE_RUN,
                reason_code="late_fragment_before_action_commit",
            )
        # Audit-only is exactly the committed case, and supersession is exactly not.
        with self.assertRaises(ValidationError):
            RunContinuation(
                **base,
                observed_conversation_revision=5,
                disposition=RunContinuationDisposition.AUDIT_ONLY,
                reason_code="late_fragment_after_action_commit",
            )
        with self.assertRaises(ValidationError):
            RunContinuation(
                **base,
                observed_conversation_revision=5,
                disposition=RunContinuationDisposition.SUPERSEDE_ACTIVE_RUN,
                reason_code="late_fragment_before_action_commit",
                action_commit_id="commit-1",
            )


class ClarificationPolicyTests(unittest.TestCase):
    def test_attempts_one_and_two_clarify_and_third_hands_off(self) -> None:
        first = next_clarification(0)
        second = next_clarification(1)
        third = next_clarification(2)

        self.assertEqual(ClarificationOutcome.CLARIFY, first.outcome)
        self.assertEqual(RunStatus.NEEDS_CLARIFICATION, first.target_status)
        self.assertEqual(ClarificationOutcome.CLARIFY, second.outcome)
        self.assertEqual(RunStatus.NEEDS_CLARIFICATION, second.target_status)
        self.assertEqual(ClarificationOutcome.HANDOFF, third.outcome)
        self.assertEqual(RunStatus.HANDOFF, third.target_status)
        self.assertEqual("clarification_attempts_exhausted", third.reason_code)

    def test_invalid_or_post_handoff_attempt_count_fails_closed(self) -> None:
        for invalid in (-1, 3):
            with self.subTest(invalid=invalid), self.assertRaises(
                AssemblyRevisionConflict
            ):
                next_clarification(invalid)
        with self.assertRaises(TypeError):
            next_clarification(True)


if __name__ == "__main__":
    unittest.main()
