from __future__ import annotations

import json
from collections.abc import Callable
from importlib import import_module
from time import monotonic_ns
from typing import Annotated, Any, Protocol, cast

from pydantic import Field, StringConstraints, model_validator

from intent_platform.application.model_gateway import (
    ModelGatewayContractError,
    ModelGatewayError,
    ModelUsageMetadata,
    StructuredModelRequest,
    StructuredModelResponse,
    model_profile_material,
)
from intent_platform.domain.base import ContractModel, VersionedRef, fingerprint_text


class OpenAIProviderUnavailable(ModelGatewayError):
    """Raised without provider details when the optional SDK cannot be used."""


class _ResponsesResource(Protocol):
    def create(self, **kwargs: object) -> object: ...


class OpenAIResponsesClient(Protocol):
    responses: _ResponsesResource


type MonotonicClock = Callable[[], int]


class OpenAICostRates(ContractModel):
    """Injected price table in integer micro-units per one million tokens."""

    input_per_million_microunits: Annotated[int, Field(ge=0)] = 0
    cached_input_per_million_microunits: Annotated[int, Field(ge=0)] = 0
    output_per_million_microunits: Annotated[int, Field(ge=0)] = 0

    def cost_microunits(
        self,
        *,
        input_tokens: int,
        cached_input_tokens: int,
        output_tokens: int,
    ) -> int:
        uncached_input_tokens = input_tokens - cached_input_tokens
        numerator = (
            uncached_input_tokens * self.input_per_million_microunits
            + cached_input_tokens * self.cached_input_per_million_microunits
            + output_tokens * self.output_per_million_microunits
        )
        return 0 if numerator == 0 else (numerator + 999_999) // 1_000_000


class OpenAIResponsesConfiguration(ContractModel):
    """Exact provider configuration named by the run dependency lock."""

    model_profile_ref: VersionedRef
    prompt_ref: VersionedRef
    model: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    instructions: Annotated[str, StringConstraints(min_length=1, max_length=32_000)]
    schema_name: Annotated[
        str,
        StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,63}$"),
    ] = "understanding_output"
    max_output_tokens: Annotated[int, Field(ge=128, le=8_192)] = 2_048
    request_timeout_seconds: Annotated[float, Field(ge=0.1, le=120.0)] = 30.0
    cost_rates: OpenAICostRates = OpenAICostRates()

    @model_validator(mode="after")
    def validate_exact_pins(self) -> OpenAIResponsesConfiguration:
        if self.model_profile_ref.kind != "model":
            raise ValueError("OpenAI configuration must pin a model reference")
        if self.prompt_ref.kind != "prompt":
            raise ValueError("OpenAI configuration must pin a prompt reference")
        expected_model_material = model_profile_material(
            self.model,
            self.max_output_tokens,
        )
        if self.model_profile_ref.fingerprint != fingerprint_text(
            expected_model_material
        ):
            raise ValueError(
                "model profile fingerprint must name exact semantic model settings"
            )
        if self.prompt_ref.fingerprint != fingerprint_text(self.instructions):
            raise ValueError("prompt fingerprint must name the exact instructions")
        return self


class OpenAIResponsesGateway:
    """Responses API adapter with strict JSON Schema and provider retries disabled."""

    def __init__(
        self,
        *,
        client: OpenAIResponsesClient,
        configuration: OpenAIResponsesConfiguration,
        monotonic_clock: MonotonicClock = monotonic_ns,
    ) -> None:
        self._client = client
        self._configuration = configuration
        self._monotonic_clock = monotonic_clock

    def invoke(self, request: StructuredModelRequest) -> StructuredModelResponse:
        self._assert_request_pins(request)
        try:
            output_schema = json.loads(request.output_schema_json)
        except json.JSONDecodeError as exc:
            raise ModelGatewayContractError("model output schema is not JSON") from exc
        if not isinstance(output_schema, dict):
            raise ModelGatewayContractError("model output schema must be a JSON object")

        started_at = self._monotonic_clock()
        try:
            response = self._client.responses.create(
                model=self._configuration.model,
                instructions=self._configuration.instructions,
                input=_input_payload(request),
                text={
                    "format": {
                        "type": "json_schema",
                        "name": self._configuration.schema_name,
                        "strict": True,
                        "schema": output_schema,
                    }
                },
                max_output_tokens=self._configuration.max_output_tokens,
                timeout=min(
                    request.timeout_seconds,
                    self._configuration.request_timeout_seconds,
                ),
                store=False,
            )
        except Exception:
            raise OpenAIProviderUnavailable("OpenAI Responses request failed") from None
        elapsed_ns = max(0, self._monotonic_clock() - started_at)
        return self._response_from_provider(response, latency_ms=elapsed_ns // 1_000_000)

    def _assert_request_pins(self, request: StructuredModelRequest) -> None:
        if request.model_profile_ref != self._configuration.model_profile_ref:
            raise ModelGatewayContractError("model request is not pinned to this adapter")
        if request.prompt_ref != self._configuration.prompt_ref:
            raise ModelGatewayContractError("prompt request is not pinned to this adapter")

    def _response_from_provider(
        self,
        response: object,
        *,
        latency_ms: int,
    ) -> StructuredModelResponse:
        output_text = getattr(response, "output_text", None)
        if not isinstance(output_text, str) or len(output_text) < 2:
            raise ModelGatewayContractError("provider returned no structured output")
        usage = getattr(response, "usage", None)
        input_tokens = _required_nonnegative_int(usage, "input_tokens")
        output_tokens = _required_nonnegative_int(usage, "output_tokens")
        total_tokens = _required_nonnegative_int(usage, "total_tokens")
        details = getattr(usage, "input_tokens_details", None)
        cached_input_tokens = _optional_nonnegative_int(details, "cached_tokens")
        provider_request_id = getattr(response, "id", None)
        if not isinstance(provider_request_id, str) or not 1 <= len(provider_request_id) <= 160:
            raise ModelGatewayContractError("provider response has an invalid request id")
        cost_microunits = self._configuration.cost_rates.cost_microunits(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
        )
        try:
            metadata = ModelUsageMetadata(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached_input_tokens,
                total_tokens=total_tokens,
                latency_ms=latency_ms,
                cost_microunits=cost_microunits,
                provider_request_id=provider_request_id,
            )
            return StructuredModelResponse(output_json=output_text, usage=metadata)
        except ValueError as exc:
            raise ModelGatewayContractError(
                "provider response usage violates the model gateway contract"
            ) from exc


def _input_payload(request: StructuredModelRequest) -> str | list[dict[str, str]]:
    """Keep three channels apart: pinned prompt, rejection notice, untrusted turn.

    The pinned instructions stay exactly as their fingerprint names them, so a
    repair never widens the prompt bundle behind the dependency lock. The
    rejection notice is ours and must not read as something the user said, so it
    travels as its own system message rather than appended to the turn.
    """

    if request.repair_feedback is None:
        return request.input_text
    return [
        {"role": "system", "content": request.repair_feedback},
        {"role": "user", "content": request.input_text},
    ]


def create_openai_responses_gateway(
    *,
    api_key: str,
    configuration: OpenAIResponsesConfiguration,
) -> OpenAIResponsesGateway:
    """Load the optional SDK without allowing hidden SDK retries to cross the budget."""

    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("OpenAI API key must be non-empty")
    try:
        openai_module = import_module("openai")
    except (ImportError, ModuleNotFoundError) as exc:
        raise OpenAIProviderUnavailable(
            "OpenAI SDK is unavailable; install the 'gpt' extra"
        ) from exc
    try:
        openai_factory = getattr(openai_module, "OpenAI", None)
        if not callable(openai_factory):
            raise TypeError("OpenAI SDK has no client factory")
        client = openai_factory(
            api_key=api_key.strip(),
            max_retries=0,
            timeout=configuration.request_timeout_seconds,
        )
    except Exception:
        raise OpenAIProviderUnavailable("OpenAI client initialization failed") from None
    return OpenAIResponsesGateway(
        client=cast(OpenAIResponsesClient, cast(Any, client)),
        configuration=configuration,
    )


def _required_nonnegative_int(value: object, field: str) -> int:
    result = getattr(value, field, None)
    if type(result) is not int or result < 0:
        raise ModelGatewayContractError(f"provider usage has an invalid {field}")
    return result


def _optional_nonnegative_int(value: object, field: str) -> int:
    result = getattr(value, field, 0)
    if result is None:
        return 0
    if type(result) is not int or result < 0:
        raise ModelGatewayContractError(f"provider usage has an invalid {field}")
    return result
