from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from intent_platform.application.model_gateway import (
    ModelGatewayContractError,
    StructuredModelRequest,
    model_profile_material,
)
from intent_platform.application.openai_responses_gateway import (
    OpenAICostRates,
    OpenAIProviderUnavailable,
    OpenAIResponsesConfiguration,
    OpenAIResponsesGateway,
)
from intent_platform.application.understanding_runtime import (
    canonical_understanding_schema_json,
    understanding_schema_ref,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from pydantic import ValidationError

from tests.unit.test_model_gateway import request

INSTRUCTIONS = "Classify intent and return only the requested structured output."
MODEL_NAME = "gpt-5.6-luna"
MODEL_REF = VersionedRef(
    kind="model",
    definition_id="understanding-quality",
    version="1.0.0",
    fingerprint=fingerprint_text(model_profile_material(MODEL_NAME, 2_048)),
)
PROMPT_REF = VersionedRef(
    kind="prompt",
    definition_id="understanding-prompt",
    version="1.0.0",
    fingerprint=fingerprint_text(INSTRUCTIONS),
)


class FakeResponses:
    def __init__(self, response: object | Exception) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    def create(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FakeClient:
    def __init__(self, response: object | Exception) -> None:
        self.responses = FakeResponses(response)


def configuration() -> OpenAIResponsesConfiguration:
    return OpenAIResponsesConfiguration(
        model_profile_ref=MODEL_REF,
        prompt_ref=PROMPT_REF,
        model=MODEL_NAME,
        instructions=INSTRUCTIONS,
        cost_rates=OpenAICostRates(
            input_per_million_microunits=2_000_000,
            cached_input_per_million_microunits=500_000,
            output_per_million_microunits=8_000_000,
        ),
    )


def invocation() -> StructuredModelRequest:
    return request().model_copy(
        update={
            "model_profile_ref": MODEL_REF,
            "prompt_ref": PROMPT_REF,
            "output_schema_ref": understanding_schema_ref(),
            "output_schema_json": canonical_understanding_schema_json(),
        }
    )


class OpenAIResponsesGatewayTests(unittest.TestCase):
    def test_sends_exact_schema_without_storage_or_hidden_context(self) -> None:
        provider_response = SimpleNamespace(
            id="resp-1",
            output_text='{"language":"ru","semantic_status":"complete","intents":[]}',
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=4,
                total_tokens=14,
                input_tokens_details=SimpleNamespace(cached_tokens=3),
            ),
        )
        client = FakeClient(provider_response)
        ticks = iter((1_000_000_000, 1_017_900_000))
        gateway = OpenAIResponsesGateway(
            client=client,
            configuration=configuration(),
            monotonic_clock=lambda: next(ticks),
        )

        result = gateway.invoke(invocation())

        self.assertEqual(provider_response.output_text, result.output_json)
        self.assertEqual(48, result.usage.cost_microunits)
        self.assertEqual(17, result.usage.latency_ms)
        call = client.responses.calls[0]
        self.assertEqual(MODEL_NAME, call["model"])
        self.assertEqual(INSTRUCTIONS, call["instructions"])
        self.assertEqual(2_048, call["max_output_tokens"])
        self.assertEqual(30.0, call["timeout"])
        self.assertFalse(call["store"])
        self.assertNotIn("tenant-a", json.dumps(call))
        format_payload = call["text"]
        self.assertIsInstance(format_payload, dict)
        self.assertEqual(
            json.loads(canonical_understanding_schema_json()),
            format_payload["format"]["schema"],  # type: ignore[index]
        )

    def test_a_repair_keeps_the_prompt_the_rejection_and_the_turn_apart(self) -> None:
        provider_response = SimpleNamespace(
            id="resp-2",
            output_text='{"language":"ru","semantic_status":"incomplete","intents":[]}',
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=4,
                total_tokens=14,
                input_tokens_details=SimpleNamespace(cached_tokens=0),
            ),
        )
        client = FakeClient(provider_response)
        gateway = OpenAIResponsesGateway(client=client, configuration=configuration())
        repair = invocation().model_copy(
            update={
                "attempt_number": 2,
                "attempt_id": "attempt-2",
                "repair_of_attempt_id": "attempt-1",
                "repair_feedback": "semantic_status: rejected by the contract",
            }
        )

        gateway.invoke(repair)

        call = client.responses.calls[0]
        # The pinned bundle is exactly what its fingerprint names; a repair may
        # not widen it.
        self.assertEqual(INSTRUCTIONS, call["instructions"])
        self.assertEqual(
            [
                {"role": "system", "content": "semantic_status: rejected by the contract"},
                {"role": "user", "content": repair.input_text},
            ],
            call["input"],
        )

    def test_a_first_attempt_sends_the_turn_and_nothing_else(self) -> None:
        provider_response = SimpleNamespace(
            id="resp-3",
            output_text='{"language":"ru","semantic_status":"incomplete","intents":[]}',
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=4,
                total_tokens=14,
                input_tokens_details=SimpleNamespace(cached_tokens=0),
            ),
        )
        client = FakeClient(provider_response)
        gateway = OpenAIResponsesGateway(client=client, configuration=configuration())
        first = invocation()

        gateway.invoke(first)

        self.assertEqual(first.input_text, client.responses.calls[0]["input"])

    def test_rejects_unpinned_request_before_provider_io(self) -> None:
        client = FakeClient(RuntimeError("must not be called"))
        gateway = OpenAIResponsesGateway(client=client, configuration=configuration())
        with self.assertRaises(ModelGatewayContractError):
            gateway.invoke(request())
        self.assertEqual([], client.responses.calls)

    def test_provider_failure_is_sanitized(self) -> None:
        client = FakeClient(RuntimeError("sk-secret raw-user-message"))
        gateway = OpenAIResponsesGateway(client=client, configuration=configuration())
        with self.assertRaises(OpenAIProviderUnavailable) as raised:
            gateway.invoke(invocation())
        self.assertNotIn("secret", str(raised.exception))
        self.assertNotIn("raw-user-message", str(raised.exception))

    def test_invalid_provider_usage_fails_closed(self) -> None:
        response = SimpleNamespace(
            id="resp-1",
            output_text="{}",
            usage=SimpleNamespace(
                input_tokens=2,
                output_tokens=1,
                total_tokens=99,
                input_tokens_details=SimpleNamespace(cached_tokens=0),
            ),
        )
        gateway = OpenAIResponsesGateway(
            client=FakeClient(response),
            configuration=configuration(),
        )
        with self.assertRaises(ModelGatewayContractError):
            gateway.invoke(invocation())

    def test_configuration_fingerprints_exact_model_and_prompt(self) -> None:
        with self.assertRaises(ValidationError):
            OpenAIResponsesConfiguration(
                model_profile_ref=MODEL_REF,
                prompt_ref=PROMPT_REF,
                model="different-model",
                instructions=INSTRUCTIONS,
            )
        with self.assertRaises(ValidationError):
            OpenAIResponsesConfiguration(
                model_profile_ref=MODEL_REF,
                prompt_ref=PROMPT_REF,
                model=MODEL_NAME,
                instructions=INSTRUCTIONS,
                max_output_tokens=127,
            )


if __name__ == "__main__":
    unittest.main()
