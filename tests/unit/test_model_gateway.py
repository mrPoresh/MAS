from __future__ import annotations

import json
import unittest
from concurrent.futures import ThreadPoolExecutor

from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    InMemoryModelCallReservations,
    ModelCallBudgetExceeded,
    ModelScriptExhaustedError,
    ModelUsageMetadata,
    ModelUsageTotals,
    StructuredModelRequest,
    StructuredModelResponse,
)
from intent_platform.application.understanding_runtime import (
    canonical_understanding_schema_json,
    understanding_schema_ref,
)
from intent_platform.domain.base import fingerprint_text
from pydantic import ValidationError

from tests.unit.factories import MODEL, NOW, PROMPT


def usage(*, input_tokens: int = 8, output_tokens: int = 3) -> ModelUsageMetadata:
    return ModelUsageMetadata(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=2,
        total_tokens=input_tokens + output_tokens,
        latency_ms=17,
        cost_microunits=41,
        provider_request_id="provider-1",
    )


def request(*, attempt_number: int = 1) -> StructuredModelRequest:
    schema_json = canonical_understanding_schema_json()
    input_text = "Когда моя выплата?"
    return StructuredModelRequest(
        tenant_id="tenant-a",
        run_id="run-1",
        turn_fingerprint=fingerprint_text("turn"),
        model_input_fingerprint=fingerprint_text(input_text),
        attempt_id=f"attempt-{attempt_number}",
        attempt_number=attempt_number,
        model_profile_ref=MODEL,
        prompt_ref=PROMPT,
        output_schema_ref=understanding_schema_ref(),
        output_schema_json=schema_json,
        input_text=input_text,
        repair_of_attempt_id="attempt-1" if attempt_number == 2 else None,
    )


class RepairFeedbackContractTests(unittest.TestCase):
    def test_feedback_belongs_only_to_a_repair(self) -> None:
        # A first attempt has nothing to repair, so it can carry no rejection.
        with self.assertRaises(ValidationError):
            StructuredModelRequest.model_validate(
                {**request().model_dump(), "repair_feedback": "rejected"},
                strict=True,
            )

    def test_a_repair_may_carry_the_rejection_that_caused_it(self) -> None:
        repair = StructuredModelRequest.model_validate(
            {
                **request(attempt_number=2).model_dump(),
                "repair_feedback": "semantic_status: rejected by the contract",
            },
            strict=True,
        )

        self.assertEqual(
            "semantic_status: rejected by the contract",
            repair.repair_feedback,
        )


class StructuredGatewayContractTests(unittest.TestCase):
    def test_request_pins_exact_canonical_schema(self) -> None:
        invocation = request()
        self.assertEqual("model", invocation.model_profile_ref.kind)
        self.assertEqual("prompt", invocation.prompt_ref.kind)
        self.assertEqual("schema", invocation.output_schema_ref.kind)
        self.assertEqual(
            fingerprint_text(invocation.output_schema_json),
            invocation.output_schema_ref.fingerprint,
        )
        schema = json.loads(invocation.output_schema_json)
        self.assertEqual(
            set(schema["properties"]),
            set(schema["required"]),
        )
        intent_schema = schema["$defs"]["UnderstandingIntentOutput"]
        self.assertEqual(
            set(intent_schema["properties"]),
            set(intent_schema["required"]),
        )

    def test_request_rejects_schema_fingerprint_drift(self) -> None:
        invocation = request()
        with self.assertRaises(ValidationError):
            StructuredModelRequest(
                **invocation.model_dump(mode="python", exclude={"output_schema_json"}),
                output_schema_json="{}",
            )

    def test_request_rejects_model_input_fingerprint_drift(self) -> None:
        invocation = request()
        with self.assertRaises(ValidationError):
            StructuredModelRequest(
                **invocation.model_dump(
                    mode="python",
                    exclude={"model_input_fingerprint"},
                ),
                model_input_fingerprint=fingerprint_text("another input"),
            )

    def test_request_accepts_bounded_history_plus_turn_envelope(self) -> None:
        invocation = request()
        combined = "x" * 25_000
        accepted = StructuredModelRequest(
            **invocation.model_dump(
                mode="python",
                exclude={"input_text", "model_input_fingerprint"},
            ),
            input_text=combined,
            model_input_fingerprint=fingerprint_text(combined),
        )
        self.assertEqual(25_000, len(accepted.input_text))
        with self.assertRaises(ValidationError):
            StructuredModelRequest(
                **invocation.model_dump(
                    mode="python",
                    exclude={"input_text", "model_input_fingerprint"},
                ),
                input_text="x" * 32_001,
                model_input_fingerprint=fingerprint_text("x" * 32_001),
            )

    def test_usage_is_strict_and_aggregates_integer_cost(self) -> None:
        first = usage()
        second = usage(input_tokens=4, output_tokens=2)
        totals = ModelUsageTotals.from_calls((first, second))
        self.assertEqual(17, totals.total_tokens)
        self.assertEqual(82, totals.cost_microunits)
        self.assertEqual(34, totals.latency_ms)
        with self.assertRaises(ValidationError):
            ModelUsageMetadata(
                input_tokens=8,
                output_tokens=3,
                total_tokens=99,
                latency_ms=1,
                cost_microunits=1,
            )

    def test_fake_is_deterministic_and_records_failed_invocations(self) -> None:
        response = StructuredModelResponse(output_json='{"ok":true}', usage=usage())
        gateway = DeterministicFakeModelGateway((RuntimeError("offline"), response))
        with self.assertRaises(RuntimeError):
            gateway.invoke(request())
        self.assertIs(response, gateway.invoke(request(attempt_number=2)))
        self.assertEqual((1, 2), tuple(call.attempt_number for call in gateway.calls))
        with self.assertRaises(ModelScriptExhaustedError):
            gateway.invoke(request())


class AtomicReservationTests(unittest.TestCase):
    def test_concurrent_third_attempt_cannot_cross_platform_ceiling(self) -> None:
        reservations = InMemoryModelCallReservations()

        def reserve(index: int) -> bool:
            try:
                reservations.reserve_call(
                    tenant_id="tenant-a",
                    run_id="run-1",
                    attempt_id=f"attempt-{index}",
                    max_calls=2,
                    reserved_at=NOW,
                )
            except ModelCallBudgetExceeded:
                return False
            return True

        with ThreadPoolExecutor(max_workers=8) as pool:
            accepted = tuple(pool.map(reserve, range(8)))
        self.assertEqual(2, sum(accepted))
        self.assertEqual(
            2,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )

    def test_reservations_are_tenant_scoped_and_attempt_replay_is_idempotent(self) -> None:
        reservations = InMemoryModelCallReservations()
        first = reservations.reserve_call(
            tenant_id="tenant-a",
            run_id="run-1",
            attempt_id="attempt-1",
            max_calls=2,
            reserved_at=NOW,
        )
        replay = reservations.reserve_call(
            tenant_id="tenant-a",
            run_id="run-1",
            attempt_id="attempt-1",
            max_calls=2,
            reserved_at=NOW,
        )
        other_tenant = reservations.reserve_call(
            tenant_id="tenant-b",
            run_id="run-1",
            attempt_id="attempt-1",
            max_calls=2,
            reserved_at=NOW,
        )
        self.assertFalse(first.replayed)
        self.assertTrue(replay.replayed)
        self.assertEqual(1, replay.call_number)
        self.assertEqual(1, other_tenant.call_number)
        self.assertEqual(
            1,
            reservations.reserved_calls(tenant_id="tenant-a", run_id="run-1"),
        )

    def test_configured_limit_cannot_exceed_platform_ceiling(self) -> None:
        reservations = InMemoryModelCallReservations()
        with self.assertRaises(ValueError):
            reservations.reserve_call(
                tenant_id="tenant-a",
                run_id="run-1",
                attempt_id="attempt-1",
                max_calls=3,
                reserved_at=NOW,
            )


if __name__ == "__main__":
    unittest.main()
