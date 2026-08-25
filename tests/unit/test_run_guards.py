from __future__ import annotations

import unittest

from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.enums import IntentId, RiskLevel, RunStatus, SemanticStatus
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_checkpoint_transition,
    reserve_run_usage,
)
from intent_platform.domain.run import RunCheckpoint, RunUsage
from pydantic import ValidationError

from tests.unit.factories import MODEL, PROMPT, artifact_ref, context, meta


def understanding(*, model_calls_used: int = 1) -> UnderstandingResult:
    intent = IntentHypothesis(
        meta=meta("intent-1"),
        intent_id=IntentId.BONUS_REQUEST,
        confidence=0.9,
        risk_hints=(RiskLevel.MEDIUM,),
    )
    return UnderstandingResult(
        meta=meta("understanding").model_copy(update={"schema_version": "2.0"}),
        turn_fingerprint=fingerprint_text("turn"),
        model_input_fingerprint=fingerprint_text("text"),
        language="ru",
        semantic_status=SemanticStatus.COMPLETE,
        intents=(intent,),
        model_profile_ref=MODEL,
        prompt_ref=PROMPT,
        model_calls_used=model_calls_used,
    )


class CumulativeBudgetTests(unittest.TestCase):
    def test_model_calls_are_cumulative(self) -> None:
        usage = RunUsage(model_calls=2)
        with self.assertRaises(InvariantViolation):
            reserve_run_usage(context(), usage, model_calls=1)

    def test_read_calls_are_cumulative(self) -> None:
        usage = RunUsage(read_tool_calls=4, max_parallel_reads_observed=4)
        with self.assertRaises(InvariantViolation):
            reserve_run_usage(context(), usage, read_tool_calls=1)

    def test_state_changing_actions_are_cumulative(self) -> None:
        usage = RunUsage(state_changing_actions=1)
        with self.assertRaises(InvariantViolation):
            reserve_run_usage(context(), usage, state_changing_actions=1)


class CheckpointTests(unittest.TestCase):
    def test_checkpoint_references_must_match_scope_and_kind(self) -> None:
        with self.assertRaises(ValidationError):
            RunCheckpoint(
                meta=meta("checkpoint"),
                status=RunStatus.INFERRED,
                run_revision=1,
                understanding_ref=artifact_ref(
                    "understanding",
                    "understanding_result",
                    tenant_id="tenant-b",
                ),
            )
        with self.assertRaises(ValidationError):
            RunCheckpoint(
                meta=meta("checkpoint"),
                status=RunStatus.INFERRED,
                run_revision=1,
                understanding_ref=artifact_ref(
                    "understanding",
                    "verification_result",
                ),
            )

    def test_command_ready_requires_complete_chain(self) -> None:
        with self.assertRaises(ValidationError):
            RunCheckpoint(
                meta=meta("checkpoint"),
                status=RunStatus.COMMAND_READY,
                run_revision=4,
            )

    def test_completed_action_requires_receipt(self) -> None:
        with self.assertRaises(ValidationError):
            RunCheckpoint(
                meta=meta("checkpoint"),
                status=RunStatus.COMPLETED,
                run_revision=9,
                verification_ref=artifact_ref("verification", "verification_result"),
                proposal_ref=artifact_ref("proposal", "action_proposal"),
                authorization_ref=artifact_ref(
                    "authorization", "authorization_record"
                ),
                command_ref=artifact_ref("command", "action_command"),
                terminal_reason="success",
            )

    def test_terminal_checkpoint_requires_reason(self) -> None:
        with self.assertRaises(ValidationError):
            RunCheckpoint(
                meta=meta("checkpoint"),
                status=RunStatus.HANDOFF,
                run_revision=2,
            )

    def test_transition_requires_next_revision(self) -> None:
        result = understanding()
        previous = RunCheckpoint(
            meta=meta("checkpoint-0"),
            status=RunStatus.CREATED,
            run_revision=0,
        )
        target = RunCheckpoint(
            meta=meta("checkpoint-1"),
            status=RunStatus.INFERRED,
            run_revision=1,
            usage=RunUsage(model_calls=1),
            understanding_ref=result.to_ref(),
        )
        assert_checkpoint_transition(
            context(),
            previous,
            target,
            understanding=result,
        )
        skipped_revision = target.model_copy(update={"run_revision": 2})
        with self.assertRaises(InvariantViolation):
            assert_checkpoint_transition(
                context(),
                previous,
                skipped_revision,
                understanding=result,
            )

    def test_understanding_usage_must_match_artifact(self) -> None:
        result = understanding(model_calls_used=2)
        previous = RunCheckpoint(
            meta=meta("checkpoint-0"),
            status=RunStatus.CREATED,
            run_revision=0,
        )
        understated = RunCheckpoint(
            meta=meta("checkpoint-1"),
            status=RunStatus.INFERRED,
            run_revision=1,
            usage=RunUsage(model_calls=0),
            understanding_ref=result.to_ref(),
        )
        with self.assertRaises(InvariantViolation):
            assert_checkpoint_transition(
                context(),
                previous,
                understated,
                understanding=result,
            )

    def test_checkpoint_cannot_drop_a_previously_recorded_reference(self) -> None:
        previous = RunCheckpoint(
            meta=meta("checkpoint-verified"),
            status=RunStatus.VERIFIED,
            run_revision=5,
            understanding_ref=artifact_ref(
                "understanding",
                "understanding_result",
            ),
            verification_ref=artifact_ref(
                "verification",
                "verification_result",
            ),
        )
        target = RunCheckpoint(
            meta=meta("checkpoint-proposed"),
            status=RunStatus.PROPOSED,
            run_revision=6,
            verification_ref=previous.verification_ref,
            proposal_ref=artifact_ref("proposal", "action_proposal"),
        )
        with self.assertRaises(InvariantViolation):
            assert_checkpoint_transition(context(), previous, target)


if __name__ == "__main__":
    unittest.main()
