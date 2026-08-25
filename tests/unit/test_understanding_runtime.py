from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta

from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    InMemoryModelCallReservations,
    ModelCallAttemptStatus,
    ModelCallReservation,
    ModelUsageMetadata,
    StructuredModelResponse,
)
from intent_platform.application.understanding_runtime import (
    UnderstandingFailedClosed,
    UnderstandingFailureReason,
    UnderstandingRuntime,
    UnderstandingSucceeded,
    canonical_understanding_schema_json,
)
from intent_platform.domain.enums import IntentId, SemanticStatus
from intent_platform.domain.limits import ExecutionLimits

from tests.unit.factories import NOW, context


def usage(*, suffix: int = 1) -> ModelUsageMetadata:
    return ModelUsageMetadata(
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=2,
        total_tokens=15,
        latency_ms=20 * suffix,
        cost_microunits=30 * suffix,
        provider_request_id=f"provider-{suffix}",
    )


def response(payload: object, *, suffix: int = 1) -> StructuredModelResponse:
    return StructuredModelResponse(
        output_json=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        usage=usage(suffix=suffix),
    )


def valid_payload() -> dict[str, object]:
    return {
        "language": "ru",
        "semantic_status": "complete",
        "intents": [
            {
                "intent_id": "payout_status",
                "confidence": 0.97,
                "explicit_action_requested": False,
                "entities": [{"name": "payout.reference", "value": "latest"}],
                "missing_fields": [],
            },
            {
                "intent_id": "bonus_request",
                "confidence": 0.91,
                "explicit_action_requested": True,
                "entities": [{"name": "bonus.kind", "value": "loyalty"}],
                "missing_fields": ["bonus.confirmation"],
            },
        ],
    }


def runtime(
    *script: StructuredModelResponse | Exception,
) -> tuple[UnderstandingRuntime, DeterministicFakeModelGateway, InMemoryModelCallReservations]:
    gateway = DeterministicFakeModelGateway(script)
    reservations = InMemoryModelCallReservations()
    return (
        UnderstandingRuntime(
            gateway=gateway,
            reservations=reservations,
            clock=lambda: NOW,
        ),
        gateway,
        reservations,
    )


class UnderstandingRuntimeTests(unittest.TestCase):
    def test_valid_output_builds_scoped_artifacts_and_usage(self) -> None:
        service, gateway, reservations = runtime(response(valid_payload()))
        outcome = service.understand(
            context(model_input="Когда моя выплата и могу ли я получить бонус?"),
            "Когда моя выплата и могу ли я получить бонус?",
        )
        self.assertIsInstance(outcome, UnderstandingSucceeded)
        assert isinstance(outcome, UnderstandingSucceeded)
        self.assertEqual(SemanticStatus.COMPLETE, outcome.result.semantic_status)
        self.assertEqual("ru", outcome.result.language)
        self.assertEqual(
            (IntentId.PAYOUT_STATUS, IntentId.BONUS_REQUEST),
            tuple(intent.intent_id for intent in outcome.result.intents),
        )
        self.assertEqual(2, len(outcome.entities))
        self.assertEqual(
            ("bonus.confirmation",),
            outcome.result.intents[1].missing_fields,
        )
        self.assertEqual(1, outcome.result.model_calls_used)
        self.assertEqual(15, outcome.usage.total_tokens)
        self.assertEqual(30, outcome.usage.cost_microunits)
        self.assertEqual(
            1,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )
        invocation = gateway.calls[0]
        self.assertEqual(context().dependency_lock.model_profile, invocation.model_profile_ref)
        self.assertEqual(context().dependency_lock.prompt_bundle, invocation.prompt_ref)
        self.assertEqual(
            canonical_understanding_schema_json(),
            invocation.output_schema_json,
        )
        self.assertIn('"maxItems":3', invocation.output_schema_json)
        self.assertIn('"bonus_request_status"', invocation.output_schema_json)
        self.assertNotIn("permission", invocation.output_schema_json.lower())
        self.assertNotIn("authorization", invocation.output_schema_json.lower())

    def test_zero_intents_is_valid_only_for_clarification_semantics(self) -> None:
        service, _, _ = runtime(
            response(
                {
                    "language": "pl",
                    "semantic_status": "ambiguous",
                    "intents": [],
                }
            )
        )
        outcome = service.understand(context(model_input="???"), "???")
        self.assertIsInstance(outcome, UnderstandingSucceeded)
        assert isinstance(outcome, UnderstandingSucceeded)
        self.assertEqual(SemanticStatus.AMBIGUOUS, outcome.result.semantic_status)
        self.assertEqual((), outcome.result.intents)

    def test_fourth_intent_is_never_truncated_and_can_use_one_repair(self) -> None:
        four_intents = valid_payload()
        four_intents["intents"] = [
            {
                "intent_id": name,
                "confidence": 0.8,
                "explicit_action_requested": False,
                "entities": [],
                "missing_fields": [],
            }
            for name in (
                "payout_status",
                "bonus_request",
                "promotions",
                "document_status",
            )
        ]
        service, gateway, reservations = runtime(
            response(four_intents),
            response(valid_payload(), suffix=2),
        )
        outcome = service.understand(
            context(model_input="combined question"),
            "combined question",
        )
        self.assertIsInstance(outcome, UnderstandingSucceeded)
        assert isinstance(outcome, UnderstandingSucceeded)
        self.assertEqual(2, outcome.result.model_calls_used)
        self.assertEqual(2, len(outcome.result.intents))
        self.assertEqual(
            (ModelCallAttemptStatus.INVALID_OUTPUT, ModelCallAttemptStatus.COMPLETED),
            tuple(attempt.status for attempt in outcome.attempts),
        )
        self.assertEqual(30, outcome.usage.total_tokens)
        self.assertEqual(gateway.calls[0].attempt_id, gateway.calls[1].repair_of_attempt_id)
        self.assertEqual(
            2,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )

    def test_a_repair_is_told_which_rule_the_first_attempt_broke(self) -> None:
        # "complete" with no intent is exactly the shape the JSON Schema cannot
        # forbid, so this is the rejection a real repair has to work from.
        service, gateway, _ = runtime(
            response({"language": "ru", "semantic_status": "complete", "intents": []}),
            response(valid_payload(), suffix=2),
        )

        outcome = service.understand(context(), "text")

        self.assertIsInstance(outcome, UnderstandingSucceeded)
        self.assertIsNone(gateway.calls[0].repair_feedback)
        feedback = gateway.calls[1].repair_feedback
        assert feedback is not None
        self.assertIn("complete understanding must contain at least one intent", feedback)
        self.assertEqual(gateway.calls[0].attempt_id, gateway.calls[1].repair_of_attempt_id)

    def test_a_repair_never_repeats_the_rejected_output(self) -> None:
        rejected = valid_payload()
        rejected["semantic_status"] = "malformed"
        rejected["intents"] = [
            {
                "intent_id": "payout_status",
                "confidence": 0.9,
                "explicit_action_requested": False,
                "entities": [{"name": "payout.reference", "value": "SECRETMARKER"}],
                "missing_fields": [],
            }
        ]
        service, gateway, _ = runtime(
            response(rejected),
            response(valid_payload(), suffix=2),
        )

        service.understand(context(), "text")

        feedback = gateway.calls[1].repair_feedback
        assert feedback is not None
        # The summary names the contract, not the output that broke it.
        self.assertNotIn("SECRETMARKER", feedback)
        self.assertIn("malformed", feedback)

    def test_a_gateway_error_leaves_the_repair_nothing_to_report(self) -> None:
        service, gateway, _ = runtime(
            RuntimeError("provider unavailable"),
            response(valid_payload(), suffix=2),
        )

        service.understand(context(), "text")

        # Nothing was rejected - the call never produced output - so the second
        # attempt is the same request, not a repair of a wrong answer.
        self.assertIsNone(gateway.calls[1].repair_feedback)
        self.assertEqual(gateway.calls[0].attempt_id, gateway.calls[1].repair_of_attempt_id)

    def test_two_malformed_outputs_return_typed_fail_closed_outcome(self) -> None:
        service, gateway, reservations = runtime(
            response({"not": "the schema"}),
            response({"language": "ru", "semantic_status": "complete", "intents": []}),
        )
        outcome = service.understand(context(), "text")
        self.assertIsInstance(outcome, UnderstandingFailedClosed)
        assert isinstance(outcome, UnderstandingFailedClosed)
        self.assertEqual(UnderstandingFailureReason.MALFORMED_OUTPUT, outcome.reason)
        self.assertFalse(hasattr(outcome, "result"))
        self.assertEqual(2, len(outcome.attempts))
        self.assertEqual(2, len(gateway.calls))
        self.assertEqual(
            2,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )

    def test_gateway_failures_are_reserved_and_typed_as_unavailable(self) -> None:
        service, gateway, reservations = runtime(
            RuntimeError("provider unavailable"),
            TimeoutError("provider timeout"),
        )
        outcome = service.understand(context(), "text")
        self.assertIsInstance(outcome, UnderstandingFailedClosed)
        assert isinstance(outcome, UnderstandingFailedClosed)
        self.assertEqual(UnderstandingFailureReason.GATEWAY_UNAVAILABLE, outcome.reason)
        self.assertEqual(0, outcome.usage.total_tokens)
        self.assertEqual(2, len(gateway.calls))
        self.assertEqual(
            2,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )

    def test_expired_deadline_prevents_provider_io_and_reservation(self) -> None:
        gateway = DeterministicFakeModelGateway((response(valid_payload()),))
        reservations = InMemoryModelCallReservations()
        service = UnderstandingRuntime(
            gateway=gateway,
            reservations=reservations,
            clock=lambda: NOW + timedelta(seconds=31),
        )

        outcome = service.understand(context(), "text")

        self.assertIsInstance(outcome, UnderstandingFailedClosed)
        assert isinstance(outcome, UnderstandingFailedClosed)
        self.assertEqual(UnderstandingFailureReason.DEADLINE_EXPIRED, outcome.reason)
        self.assertEqual((), gateway.calls)
        self.assertEqual(
            0,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )

    def test_provider_response_after_deadline_stops_before_repair_or_reads(self) -> None:
        gateway = DeterministicFakeModelGateway((response(valid_payload()),))
        reservations = InMemoryModelCallReservations()
        ticks = iter((NOW, NOW + timedelta(seconds=31)))
        service = UnderstandingRuntime(
            gateway=gateway,
            reservations=reservations,
            clock=lambda: next(ticks),
        )

        outcome = service.understand(context(), "text")

        self.assertIsInstance(outcome, UnderstandingFailedClosed)
        assert isinstance(outcome, UnderstandingFailedClosed)
        self.assertEqual(UnderstandingFailureReason.DEADLINE_EXPIRED, outcome.reason)
        self.assertEqual(ModelCallAttemptStatus.DEADLINE_EXPIRED, outcome.attempts[0].status)
        self.assertEqual(15, outcome.usage.total_tokens)
        self.assertEqual(1, len(gateway.calls))
        self.assertEqual(30.0, gateway.calls[0].timeout_seconds)

    def test_failed_first_call_still_counts_when_second_succeeds(self) -> None:
        service, _, _ = runtime(
            RuntimeError("provider unavailable"),
            response(valid_payload(), suffix=2),
        )
        outcome = service.understand(context(), "text")
        self.assertIsInstance(outcome, UnderstandingSucceeded)
        assert isinstance(outcome, UnderstandingSucceeded)
        self.assertEqual(2, outcome.result.model_calls_used)
        self.assertEqual(15, outcome.usage.total_tokens)
        self.assertEqual(
            (ModelCallAttemptStatus.GATEWAY_ERROR, ModelCallAttemptStatus.COMPLETED),
            tuple(attempt.status for attempt in outcome.attempts),
        )

    def test_permission_like_output_is_rejected_instead_of_becoming_authority(self) -> None:
        forged = valid_payload()
        intents = forged["intents"]
        assert isinstance(intents, list)
        intents[0]["authorized"] = True
        service, _, _ = runtime(response(forged), response(forged, suffix=2))
        outcome = service.understand(context(), "text")
        self.assertIsInstance(outcome, UnderstandingFailedClosed)
        assert isinstance(outcome, UnderstandingFailedClosed)
        self.assertEqual(UnderstandingFailureReason.MALFORMED_OUTPUT, outcome.reason)

    def test_configured_single_call_budget_never_retries(self) -> None:
        limited_context = context().model_copy(
            update={"limits": ExecutionLimits(max_model_calls=1)}
        )
        service, gateway, reservations = runtime(
            response({"not": "the schema"}),
            response(valid_payload(), suffix=2),
        )
        outcome = service.understand(limited_context, "text")
        self.assertIsInstance(outcome, UnderstandingFailedClosed)
        assert isinstance(outcome, UnderstandingFailedClosed)
        self.assertEqual(UnderstandingFailureReason.MALFORMED_OUTPUT, outcome.reason)
        self.assertEqual(1, len(gateway.calls))
        self.assertEqual(
            1,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )

    def test_reusing_attempt_reservation_fails_closed_without_second_provider_call(self) -> None:
        service, gateway, _ = runtime(
            response(valid_payload()),
            response(valid_payload(), suffix=2),
        )
        replay_context = context(model_input="first")
        first = service.understand(replay_context, "first")
        self.assertIsInstance(first, UnderstandingSucceeded)
        second = service.understand(replay_context, "first")
        self.assertIsInstance(second, UnderstandingFailedClosed)
        assert isinstance(second, UnderstandingFailedClosed)
        self.assertEqual(UnderstandingFailureReason.RESERVATION_REPLAYED, second.reason)
        self.assertEqual(1, len(gateway.calls))

    def test_misbound_reservation_is_rejected_before_provider_io(self) -> None:
        class MisboundReservations:
            def reserve_call(
                self,
                *,
                tenant_id: str,
                run_id: str,
                attempt_id: str,
                max_calls: int,
                reserved_at: datetime,
            ) -> ModelCallReservation:
                del tenant_id, run_id, attempt_id, max_calls, reserved_at
                return ModelCallReservation(
                    tenant_id="tenant-b",
                    run_id="other-run",
                    attempt_id="other-attempt",
                    call_number=2,
                    reserved_at=NOW,
                )

            def reserved_calls(self, *, tenant_id: str, run_id: str) -> int:
                del tenant_id, run_id
                return 1

        gateway = DeterministicFakeModelGateway((response(valid_payload()),))
        service = UnderstandingRuntime(
            gateway=gateway,
            reservations=MisboundReservations(),
            clock=lambda: NOW,
        )

        outcome = service.understand(context(), "text")

        self.assertIsInstance(outcome, UnderstandingFailedClosed)
        assert isinstance(outcome, UnderstandingFailedClosed)
        self.assertEqual(UnderstandingFailureReason.RESERVATION_REJECTED, outcome.reason)
        self.assertEqual(
            ModelCallAttemptStatus.RESERVATION_REJECTED,
            outcome.attempts[0].status,
        )
        self.assertEqual((), gateway.calls)

    def test_mismatched_model_input_fails_before_reservation_or_provider_io(self) -> None:
        service, gateway, reservations = runtime(response(valid_payload()))

        outcome = service.understand(context(model_input="bound"), "different")

        self.assertIsInstance(outcome, UnderstandingFailedClosed)
        assert isinstance(outcome, UnderstandingFailedClosed)
        self.assertEqual(
            UnderstandingFailureReason.MODEL_INPUT_BINDING_MISMATCH,
            outcome.reason,
        )
        self.assertEqual((), gateway.calls)
        self.assertEqual(
            0,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )


if __name__ == "__main__":
    unittest.main()
