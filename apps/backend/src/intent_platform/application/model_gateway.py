from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from threading import Lock
from typing import Annotated, Protocol

from pydantic import Field, StringConstraints, model_validator

from intent_platform.domain.base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    UtcDateTime,
    VersionedRef,
    fingerprint_text,
)


class ModelGatewayError(RuntimeError):
    """Base error raised at the provider-neutral model boundary."""


class ModelScriptExhaustedError(ModelGatewayError):
    """Raised when the deterministic gateway receives an unscripted call."""


class ModelGatewayContractError(ModelGatewayError):
    """Raised when a gateway response does not match its invocation."""


class ModelCallBudgetExceeded(ModelGatewayError):
    """Raised before a provider call when its run has no reservation capacity."""


class ModelCallAttemptStatus(StrEnum):
    COMPLETED = "completed"
    DEADLINE_EXPIRED = "deadline_expired"
    INVALID_OUTPUT = "invalid_output"
    GATEWAY_ERROR = "gateway_error"
    RESERVATION_REJECTED = "reservation_rejected"
    RESERVATION_REPLAYED = "reservation_replayed"


class ModelUsageMetadata(ContractModel):
    """Provider-reported usage without provider SDK types or floating-point money."""

    input_tokens: Annotated[int, Field(ge=0)]
    output_tokens: Annotated[int, Field(ge=0)]
    cached_input_tokens: Annotated[int, Field(ge=0)] = 0
    total_tokens: Annotated[int, Field(ge=0)]
    latency_ms: Annotated[int, Field(ge=0)]
    cost_microunits: Annotated[int, Field(ge=0)]
    provider_request_id: OpaqueId | None = None

    @model_validator(mode="after")
    def validate_token_accounting(self) -> ModelUsageMetadata:
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("cached input tokens cannot exceed input tokens")
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("total tokens must equal input plus output tokens")
        return self


class ModelUsageTotals(ContractModel):
    input_tokens: Annotated[int, Field(ge=0)] = 0
    output_tokens: Annotated[int, Field(ge=0)] = 0
    cached_input_tokens: Annotated[int, Field(ge=0)] = 0
    total_tokens: Annotated[int, Field(ge=0)] = 0
    latency_ms: Annotated[int, Field(ge=0)] = 0
    cost_microunits: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def validate_token_accounting(self) -> ModelUsageTotals:
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("cached input tokens cannot exceed input tokens")
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("total tokens must equal input plus output tokens")
        return self

    @classmethod
    def from_calls(cls, calls: tuple[ModelUsageMetadata, ...]) -> ModelUsageTotals:
        return cls(
            input_tokens=sum(call.input_tokens for call in calls),
            output_tokens=sum(call.output_tokens for call in calls),
            cached_input_tokens=sum(call.cached_input_tokens for call in calls),
            total_tokens=sum(call.total_tokens for call in calls),
            latency_ms=sum(call.latency_ms for call in calls),
            cost_microunits=sum(call.cost_microunits for call in calls),
        )


class StructuredModelRequest(ContractModel):
    """A version-pinned, schema-constrained request understood by any adapter."""

    tenant_id: OpaqueId
    run_id: OpaqueId
    turn_fingerprint: Fingerprint
    model_input_fingerprint: Fingerprint
    attempt_id: OpaqueId
    attempt_number: Annotated[int, Field(ge=1, le=2)]
    model_profile_ref: VersionedRef
    prompt_ref: VersionedRef
    output_schema_ref: VersionedRef
    output_schema_json: Annotated[str, StringConstraints(min_length=2, max_length=131_072)]
    # A logical turn remains capped at 12k characters, while the structured
    # simulator may also include a separately bounded 12k history plus JSON
    # framing. This accepts that exact envelope without weakening either limit.
    input_text: Annotated[str, StringConstraints(min_length=1, max_length=32_000)]
    timeout_seconds: Annotated[float, Field(ge=0.1, le=120.0)] = 30.0
    repair_of_attempt_id: OpaqueId | None = None
    # Why the previous attempt was rejected, so a repair is a repair rather than
    # a second identical call. It is derived from the pinned schema and the
    # rejected output, never authored per request, and it carries no authority:
    # an adapter may only show it to the model.
    repair_feedback: Annotated[str, StringConstraints(min_length=1, max_length=2_000)] | None = (
        None
    )

    @model_validator(mode="after")
    def validate_pins(self) -> StructuredModelRequest:
        if self.model_profile_ref.kind != "model":
            raise ValueError("model request must pin a model reference")
        if self.prompt_ref.kind != "prompt":
            raise ValueError("model request must pin a prompt reference")
        if self.output_schema_ref.kind != "schema":
            raise ValueError("model request must pin a schema reference")
        if self.output_schema_ref.fingerprint != fingerprint_text(self.output_schema_json):
            raise ValueError("output schema fingerprint does not match its exact JSON")
        if self.model_input_fingerprint != fingerprint_text(self.input_text):
            raise ValueError("model input fingerprint does not match its exact text")
        if self.attempt_number == 1 and self.repair_of_attempt_id is not None:
            raise ValueError("the first model attempt cannot repair another attempt")
        if self.attempt_number > 1 and self.repair_of_attempt_id is None:
            raise ValueError("a later model attempt must identify the repaired attempt")
        if self.repair_feedback is not None and self.repair_of_attempt_id is None:
            raise ValueError("repair feedback belongs to a repair of a named attempt")
        return self


class StructuredModelResponse(ContractModel):
    """Raw structured output is validated by the owning application runtime."""

    output_json: Annotated[str, StringConstraints(min_length=2, max_length=131_072)]
    usage: ModelUsageMetadata


class ModelGateway(Protocol):
    def invoke(self, request: StructuredModelRequest) -> StructuredModelResponse: ...


class ModelCallReservation(ContractModel):
    tenant_id: OpaqueId
    run_id: OpaqueId
    attempt_id: OpaqueId
    call_number: Annotated[int, Field(ge=1, le=2)]
    reserved_at: UtcDateTime
    replayed: bool = False


class ModelCallReservationPort(Protocol):
    def reserve_call(
        self,
        *,
        tenant_id: OpaqueId,
        run_id: OpaqueId,
        attempt_id: OpaqueId,
        max_calls: int,
        reserved_at: datetime,
    ) -> ModelCallReservation: ...

    def reserved_calls(self, *, tenant_id: OpaqueId, run_id: OpaqueId) -> int: ...


class InMemoryModelCallReservations:
    """Atomic test/local reservation ledger; durable adapters implement the same port."""

    PLATFORM_MAX_CALLS = 2

    def __init__(self) -> None:
        self._lock = Lock()
        self._reservations: dict[
            tuple[str, str], dict[str, ModelCallReservation]
        ] = {}

    def reserve_call(
        self,
        *,
        tenant_id: OpaqueId,
        run_id: OpaqueId,
        attempt_id: OpaqueId,
        max_calls: int,
        reserved_at: datetime,
    ) -> ModelCallReservation:
        if not 1 <= max_calls <= self.PLATFORM_MAX_CALLS:
            raise ValueError("model call limit must remain within the platform ceiling")
        key = (tenant_id, run_id)
        with self._lock:
            run_reservations = self._reservations.setdefault(key, {})
            existing = run_reservations.get(attempt_id)
            if existing is not None:
                return existing.model_copy(update={"replayed": True})
            if len(run_reservations) >= max_calls:
                raise ModelCallBudgetExceeded("model-call budget is exhausted")
            reservation = ModelCallReservation(
                tenant_id=tenant_id,
                run_id=run_id,
                attempt_id=attempt_id,
                call_number=len(run_reservations) + 1,
                reserved_at=reserved_at,
            )
            run_reservations[attempt_id] = reservation
            return reservation

    def reserved_calls(self, *, tenant_id: OpaqueId, run_id: OpaqueId) -> int:
        with self._lock:
            return len(self._reservations.get((tenant_id, run_id), {}))


class DeterministicFakeModelGateway:
    """Consume a fixed response script and retain immutable invocation records."""

    def __init__(
        self,
        responses: Iterable[StructuredModelResponse | Exception],
    ) -> None:
        self._responses = deque(responses)
        self._calls: list[StructuredModelRequest] = []
        self._lock = Lock()

    @property
    def calls(self) -> tuple[StructuredModelRequest, ...]:
        with self._lock:
            return tuple(self._calls)

    def invoke(self, request: StructuredModelRequest) -> StructuredModelResponse:
        with self._lock:
            self._calls.append(request)
            if not self._responses:
                raise ModelScriptExhaustedError(
                    "deterministic model gateway has no scripted response"
                )
            scripted = self._responses.popleft()
        if isinstance(scripted, Exception):
            raise scripted
        return scripted


def schema_fingerprint(schema_json: str) -> Fingerprint:
    """Name the exact schema bytes sent to a model adapter."""

    return fingerprint_text(schema_json)


def model_profile_material(model_name: str, max_output_tokens: int) -> str:
    """Canonical semantic model settings pinned by a dependency lock."""

    return f"{model_name}\x1fmax_output_tokens={max_output_tokens}"
