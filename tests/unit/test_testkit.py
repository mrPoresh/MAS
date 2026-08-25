from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.decisions import RequestBonusArgs, RevisionFence
from intent_platform.domain.enums import (
    ActionName,
    IntentId,
    ReadCallStatus,
    ReceiptStatus,
    RiskLevel,
    SemanticStatus,
)
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.retrieval import ReadCallResult, ReadCallSpec
from intent_platform.testing import (
    DeterministicIdGenerator,
    FakeClock,
    FakeContractError,
    FakeExecutor,
    FakeModel,
    FakeReadTool,
    ScriptExhaustedError,
    assert_schema_digest_snapshot,
    canonical_json_schema_snapshot,
)
from intent_platform.testing.domain_schemas import PUBLIC_DOMAIN_SCHEMA_MODELS
from pydantic import BaseModel

from tests.unit.factories import (
    ACTION,
    ACTION_BINDING,
    EXECUTOR,
    MODEL,
    NOW,
    PROMPT,
    TOOL,
    artifact_ref,
    context,
    meta,
)


def understanding(artifact_id: str) -> UnderstandingResult:
    intent = IntentHypothesis(
        meta=meta(f"{artifact_id}-intent"),
        intent_id=IntentId.BONUS_REQUEST,
        confidence=0.91,
        risk_hints=(RiskLevel.MEDIUM,),
    )
    return UnderstandingResult(
        meta=meta(artifact_id).model_copy(update={"schema_version": "2.0"}),
        turn_fingerprint=fingerprint_text("turn"),
        model_input_fingerprint=fingerprint_text("text"),
        language="ru",
        semantic_status=SemanticStatus.COMPLETE,
        intents=(intent,),
        model_profile_ref=MODEL,
        prompt_ref=PROMPT,
    )


def read_call(call_id: str) -> ReadCallSpec:
    return ReadCallSpec(
        meta=meta(f"{call_id}-spec"),
        call_id=call_id,
        tool_ref=TOOL,
        purpose="read deterministic account state",
    )


def read_result(call_id: str) -> ReadCallResult:
    return ReadCallResult(
        meta=meta(f"{call_id}-result"),
        call_id=call_id,
        tool_ref=TOOL,
        status=ReadCallStatus.COMPLETED,
        duration_ms=3,
    )


def command_and_receipt() -> tuple[ActionCommand, ExecutionReceipt]:
    ctx = context()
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
    command = ActionCommand(
        meta=meta("fake-command"),
        command_id="fake-command-1",
        action=ActionName.REQUEST_BONUS,
        action_ref=ACTION,
        arguments=arguments,
        proposal_ref=artifact_ref("proposal", "action_proposal"),
        authorization_ref=artifact_ref("authorization", "authorization_record"),
        action_binding_ref=ACTION_BINDING,
        revision_fence=fence,
        idempotency_key="tenant-a:fake-command-1",
        deadline_at=NOW + timedelta(seconds=20),
        dependency_fingerprint=ctx.dependency_lock.canonical_fingerprint(),
    )
    receipt = ExecutionReceipt(
        meta=meta("fake-receipt"),
        receipt_id="fake-receipt-1",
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
    return command, receipt


class AlphaSchema(BaseModel):
    value: str


class BetaSchema(BaseModel):
    count: int


class DeterministicPrimitiveTests(unittest.TestCase):
    def test_fake_clock_is_utc_and_monotonic(self) -> None:
        initial = datetime(2026, 8, 17, 14, 0, tzinfo=timezone(timedelta(hours=2)))
        clock = FakeClock(initial)

        self.assertEqual(clock.now(), datetime(2026, 8, 17, 12, 0, tzinfo=UTC))
        self.assertEqual(
            clock.advance(timedelta(milliseconds=250)),
            datetime(2026, 8, 17, 12, 0, 0, 250_000, tzinfo=UTC),
        )
        with self.assertRaises(ValueError):
            clock.advance(timedelta(microseconds=-1))

    def test_fake_clock_rejects_naive_time(self) -> None:
        with self.assertRaises(ValueError):
            FakeClock(datetime(2026, 8, 17, 12, 0))

    def test_deterministic_ids_restart_to_the_same_sequence(self) -> None:
        first = DeterministicIdGenerator("artifact", start=7, width=3)
        second = DeterministicIdGenerator("artifact", start=7, width=3)

        self.assertEqual(first.next_id(), "artifact-007")
        self.assertEqual(first.next_id(), "artifact-008")
        self.assertEqual(second.next_id(), "artifact-007")
        self.assertEqual(first.next_value, 9)


class ScriptedFakeTests(unittest.TestCase):
    def test_fake_model_consumes_an_ordered_script_and_records_calls(self) -> None:
        first = understanding("understanding-1")
        second = understanding("understanding-2")
        model = FakeModel((first, second))

        self.assertIs(model.understand(context(), "first message"), first)
        self.assertIs(model.understand(context(), "second message"), second)
        self.assertEqual(
            tuple(call.text for call in model.calls),
            ("first message", "second message"),
        )
        with self.assertRaises(ScriptExhaustedError):
            model.understand(context(), "third message")

    def test_fake_read_tool_is_independent_of_parallel_scheduling_order(self) -> None:
        first_call = read_call("call-1")
        second_call = read_call("call-2")
        first_result = read_result("call-1")
        second_result = read_result("call-2")
        tool = FakeReadTool(
            {
                first_call.call_id: first_result,
                second_call.call_id: second_result,
            }
        )

        self.assertIs(tool.read(context(), second_call), second_result)
        self.assertIs(tool.read(context(), first_call), first_result)
        self.assertEqual(
            tuple(call.call_id for call in tool.calls),
            ("call-2", "call-1"),
        )

    def test_fake_read_tool_rejects_a_mismatched_script(self) -> None:
        call = read_call("call-1")
        mismatched = read_result("call-2")
        tool = FakeReadTool({call.call_id: mismatched})

        with self.assertRaises(FakeContractError):
            tool.read(context(), call)

    def test_fake_executor_returns_the_same_receipt_for_retries(self) -> None:
        command, receipt = command_and_receipt()
        executor = FakeExecutor({command.idempotency_key: receipt})

        self.assertIs(executor.execute(context(), command), receipt)
        self.assertIs(executor.execute(context(), command), receipt)
        self.assertEqual(len(executor.calls), 2)
        self.assertEqual(
            executor.calls[0].command_fingerprint,
            executor.calls[1].command_fingerprint,
        )

    def test_fake_executor_rejects_key_reuse_for_another_command(self) -> None:
        command, receipt = command_and_receipt()
        executor = FakeExecutor({command.idempotency_key: receipt})
        executor.execute(context(), command)
        conflicting = command.model_copy(update={"command_id": "fake-command-2"})

        with self.assertRaises(FakeContractError):
            executor.execute(context(), conflicting)


class SchemaSnapshotTests(unittest.TestCase):
    def test_canonical_schema_snapshot_ignores_input_order(self) -> None:
        forward = canonical_json_schema_snapshot((AlphaSchema, BetaSchema))
        reverse = canonical_json_schema_snapshot((BetaSchema, AlphaSchema))

        self.assertEqual(forward, reverse)
        self.assertTrue(forward.endswith("\n"))

    def test_public_domain_schema_snapshot_is_current(self) -> None:
        snapshot_path = (
            Path(__file__).resolve().parents[1]
            / "snapshots"
            / "public_domain_schemas.snapshot.json"
        )
        assert_schema_digest_snapshot(snapshot_path, PUBLIC_DOMAIN_SCHEMA_MODELS)


if __name__ == "__main__":
    unittest.main()
