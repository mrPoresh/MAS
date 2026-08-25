from __future__ import annotations

import json
import logging
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from unittest import mock

from intent_platform.application.default_read_only_scenario import (
    DEFAULT_POLICY_REF,
    DEFAULT_VERIFIER_REF,
    DefaultScenarioRepository,
    default_dependency_lock,
    default_scenario_ref,
    model_profile_ref,
)
from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    InMemoryModelCallReservations,
    ModelUsageMetadata,
    StructuredModelResponse,
    model_profile_material,
)
from intent_platform.application.read_executor import ReadExecutor, ReadToolRegistry
from intent_platform.application.read_only_runtime import (
    ReadOnlyIntentRuntime,
    ReadOnlyRuntimeError,
)
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import (
    ReadPlanner,
    ReadPlanningError,
    ScenarioResolver,
)
from intent_platform.application.understanding_runtime import UnderstandingRuntime
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import VerificationDecision
from intent_platform.observability import FlowEvent, FlowRecorder, set_flow_recorder

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


class _CaptureExporter:
    def __init__(self) -> None:
        self.events: list[FlowEvent] = []

    def export(self, event: FlowEvent) -> None:
        self.events.append(event)


class _NoReadReservations:
    def reserve_reads(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("pure handoff or clarification must not reserve reads")


def _context(model_input: str) -> RunContext:
    lock = default_dependency_lock()
    return RunContext(
        tenant_id="tenant-a",
        subject_id="user-1",
        conversation_id="conversation-1",
        turn_id="turn-1",
        turn_fingerprint=fingerprint_text("turn"),
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text(model_input),
        run_id="run-1",
        conversation_revision=1,
        subject_revision=1,
        scenario_ref=lock.scenario,
        dependency_lock=lock,
        deadline_at=NOW + timedelta(seconds=30),
    )


def _response(*, human: bool) -> StructuredModelResponse:
    intents: list[dict[str, object]] = []
    semantic_status = "incomplete"
    if human:
        semantic_status = "complete"
        intents.append(
            {
                "intent_id": "human_operator",
                "confidence": 0.99,
                "explicit_action_requested": False,
                "entities": [],
                "missing_fields": [],
            }
        )
    return StructuredModelResponse(
        output_json=json.dumps(
            {
                "language": "ru",
                "semantic_status": semantic_status,
                "intents": intents,
            }
        ),
        usage=ModelUsageMetadata(
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
            latency_ms=1,
            cost_microunits=0,
        ),
    )


def _intent_response(intent_id: str) -> StructuredModelResponse:
    return StructuredModelResponse(
        output_json=json.dumps(
            {
                "language": "ru",
                "semantic_status": "complete",
                "intents": [
                    {
                        "intent_id": intent_id,
                        "confidence": 0.99,
                        "explicit_action_requested": False,
                        "entities": [],
                        "missing_fields": [],
                    }
                ],
            }
        ),
        usage=ModelUsageMetadata(
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
            latency_ms=1,
            cost_microunits=0,
        ),
    )


def _runtime(
    response: StructuredModelResponse,
    *,
    clock: Callable[[], datetime] = lambda: NOW,
    expected_language: str | None = None,
) -> ReadOnlyIntentRuntime:
    registry = ReadToolRegistry(())
    return ReadOnlyIntentRuntime(
        understanding=UnderstandingRuntime(
            gateway=DeterministicFakeModelGateway((response,)),
            reservations=InMemoryModelCallReservations(),
            clock=lambda: NOW,
        ),
        resolver=ScenarioResolver(DefaultScenarioRepository()),
        planner=ReadPlanner(registry),
        executor=ReadExecutor(registry, _NoReadReservations()),  # type: ignore[arg-type]
        verifier=DeterministicReadOnlyVerifier(
            verifier_ref=DEFAULT_VERIFIER_REF,
            policy_refs=(DEFAULT_POLICY_REF,),
        ),
        clock=clock,
        expected_language=expected_language,
    )


class ReadOnlyRuntimeNoReadTests(unittest.TestCase):
    def tearDown(self) -> None:
        set_flow_recorder(None)

    def test_default_scenario_pins_the_exact_configured_model(self) -> None:
        lock = default_dependency_lock("configured-model")
        self.assertEqual(model_profile_ref("configured-model"), lock.model_profile)
        self.assertEqual(
            fingerprint_text(model_profile_material("configured-model", 2_048)),
            lock.model_profile.fingerprint,
        )
        self.assertNotEqual(
            lock.model_profile,
            default_dependency_lock("configured-model", 1_024).model_profile,
        )
        scenario = DefaultScenarioRepository(model_name="configured-model").get_pinned(
            tenant_id="tenant-a",
            scenario_ref=lock.scenario,
        )
        self.assertIsNotNone(scenario)
        assert scenario is not None
        self.assertEqual(lock, scenario.dependency_lock)

    def test_a_scenario_reference_does_not_survive_a_prompt_change(self) -> None:
        # Otherwise a run pinned to this reference would resolve today to a
        # scenario that behaves differently, which is the substitution the
        # dependency lock exists to make impossible.
        pinned = default_dependency_lock("configured-model")
        other_prompt = VersionedRef(
            kind="prompt",
            definition_id="default-understanding",
            version="1.0.0",
            fingerprint=fingerprint_text("different instructions"),
        )

        with mock.patch(
            "intent_platform.application.default_read_only_scenario.DEFAULT_PROMPT_REF",
            other_prompt,
        ):
            rebuilt = default_scenario_ref("configured-model")

        self.assertNotEqual(pinned.scenario, rebuilt)
        self.assertEqual(pinned.scenario.definition_id, rebuilt.definition_id)

    def test_operator_handoff_requires_the_pinned_history_reader(self) -> None:
        with self.assertRaises(ReadPlanningError):
            _runtime(_response(human=True)).run(_context("human please"), "human please")

    def test_pure_clarification_skips_scenario_reads(self) -> None:
        result = _runtime(_response(human=False)).run(_context("???"), "???")
        self.assertEqual("completed", result.status)
        assert result.status == "completed"
        self.assertIsNone(result.read_batch)
        self.assertIsNone(result.read_execution)
        self.assertEqual(
            VerificationDecision.NEEDS_CLARIFICATION,
            result.outcome.response.aggregate_decision,
        )

    def test_a_greeting_completes_with_an_answer_and_no_read(self) -> None:
        # This whole turn used to end as failed_closed / malformed_output.
        result = _runtime(_intent_response("greeting")).run(_context("Привет"), "Привет")

        self.assertEqual("completed", result.status)
        assert result.status == "completed"
        self.assertIsNone(result.read_batch)
        self.assertIsNone(result.read_execution)
        self.assertEqual(
            VerificationDecision.APPROVED,
            result.outcome.response.aggregate_decision,
        )
        self.assertFalse(result.outcome.response.clarification_required)
        self.assertIn("Здравствуйте", result.outcome.response.text)

    def test_verify_stage_records_verdict_policy_and_response_references(self) -> None:
        capture = _CaptureExporter()
        logger = logging.getLogger("test.read-only-runtime.telemetry")
        logger.handlers[:] = [logging.NullHandler()]
        set_flow_recorder(
            FlowRecorder(
                service="worker",
                environment="test",
                logger=logger,
                exporter=capture,
            )
        )

        result = _runtime(_intent_response("greeting")).run(_context("Привет"), "Привет")

        self.assertEqual("completed", result.status)
        recorded = next(
            event
            for event in capture.events
            if event.event == "runtime.verify.outcome"
        )
        self.assertTrue(recorded.verdict_refs)
        self.assertTrue(recorded.policy_refs)
        self.assertTrue(recorded.response_refs)
        self.assertEqual(recorded.evidence_refs, ())
        self.assertEqual(recorded.verification_decision, "approved")
        self.assertTrue(
            {"understand", "scenario_resolve", "verify"}.issubset(
                {event.stage for event in capture.events}
            )
        )

    def test_trusted_source_language_mismatch_fails_before_reads(self) -> None:
        with self.assertRaises(ReadOnlyRuntimeError):
            _runtime(
                _response(human=True),
                expected_language="de-DE",
            ).run(_context("human please"), "human please")

    def test_deadline_expiring_after_understanding_stops_before_reads(self) -> None:
        ticks = iter((NOW, NOW + timedelta(seconds=31)))
        with self.assertRaises(ReadOnlyRuntimeError):
            _runtime(
                _response(human=True),
                clock=lambda: next(ticks),
            ).run(_context("human please"), "human please")


if __name__ == "__main__":
    unittest.main()
