from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, ValidationError, model_validator

from intent_platform.application.model_gateway import (
    ModelCallAttemptStatus,
    ModelCallBudgetExceeded,
    ModelCallReservation,
    ModelCallReservationPort,
    ModelGateway,
    ModelUsageMetadata,
    ModelUsageTotals,
    StructuredModelRequest,
    StructuredModelResponse,
)
from intent_platform.domain.base import (
    ArtifactMeta,
    ContractModel,
    Fingerprint,
    JsonScalar,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import IntentId, SemanticStatus
from intent_platform.domain.inference import EntityValue, IntentHypothesis, UnderstandingResult
from intent_platform.observability import current_trace, get_flow_recorder, new_trace


class UnderstandingEntityOutput(ContractModel):
    name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")]
    value: JsonScalar


class UnderstandingIntentOutput(ContractModel):
    intent_id: IntentId
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]
    explicit_action_requested: bool
    entities: Annotated[tuple[UnderstandingEntityOutput, ...], Field(max_length=24)]
    missing_fields: Annotated[
        tuple[
            Annotated[
                str,
                StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$"),
            ],
            ...,
        ],
        Field(max_length=24),
    ]

    @model_validator(mode="after")
    def reject_duplicate_fields(self) -> UnderstandingIntentOutput:
        entity_names = tuple(entity.name for entity in self.entities)
        if len(entity_names) != len(set(entity_names)):
            raise ValueError("an intent cannot repeat an entity name")
        if len(self.missing_fields) != len(set(self.missing_fields)):
            raise ValueError("an intent cannot repeat a missing field")
        return self


class UnderstandingModelOutput(ContractModel):
    """Exact structured-output schema; it intentionally has no authority fields."""

    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")]
    semantic_status: SemanticStatus
    intents: Annotated[tuple[UnderstandingIntentOutput, ...], Field(max_length=3)]

    @model_validator(mode="after")
    def validate_semantics(self) -> UnderstandingModelOutput:
        intent_ids = tuple(intent.intent_id for intent in self.intents)
        if len(intent_ids) != len(set(intent_ids)):
            raise ValueError("understanding output cannot repeat an intent")
        if self.semantic_status == SemanticStatus.COMPLETE and not self.intents:
            raise ValueError("complete understanding must contain at least one intent")
        if self.semantic_status == SemanticStatus.COMPLETE and IntentId.UNKNOWN in intent_ids:
            raise ValueError("an unknown intent cannot be a complete understanding")
        if self.semantic_status == SemanticStatus.MALFORMED:
            raise ValueError("malformed model output is not a successful understanding")
        return self


def canonical_understanding_schema_json() -> str:
    return json.dumps(
        UnderstandingModelOutput.model_json_schema(mode="validation"),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def understanding_schema_ref() -> VersionedRef:
    schema_json = canonical_understanding_schema_json()
    return VersionedRef(
        kind="schema",
        definition_id="understanding-model-output",
        version="1.0.0",
        fingerprint=fingerprint_text(schema_json),
    )


class UnderstandingFailureReason(StrEnum):
    DEADLINE_EXPIRED = "deadline_expired"
    MALFORMED_OUTPUT = "malformed_output"
    GATEWAY_UNAVAILABLE = "gateway_unavailable"
    MODEL_CALL_BUDGET_EXHAUSTED = "model_call_budget_exhausted"
    RESERVATION_REJECTED = "reservation_rejected"
    RESERVATION_REPLAYED = "reservation_replayed"
    MODEL_INPUT_BINDING_MISMATCH = "model_input_binding_mismatch"


class ModelAttemptRecord(ContractModel):
    reservation: ModelCallReservation
    status: ModelCallAttemptStatus
    usage: ModelUsageMetadata | None = None

    @model_validator(mode="after")
    def validate_usage(self) -> ModelAttemptRecord:
        if self.status in {
            ModelCallAttemptStatus.COMPLETED,
            ModelCallAttemptStatus.DEADLINE_EXPIRED,
            ModelCallAttemptStatus.INVALID_OUTPUT,
        } and self.usage is None:
            raise ValueError("a provider response must include usage metadata")
        if self.status in {
            ModelCallAttemptStatus.GATEWAY_ERROR,
            ModelCallAttemptStatus.RESERVATION_REJECTED,
            ModelCallAttemptStatus.RESERVATION_REPLAYED,
        } and self.usage is not None:
            raise ValueError("an unobserved provider response cannot include usage")
        if self.reservation.replayed != (
            self.status == ModelCallAttemptStatus.RESERVATION_REPLAYED
        ):
            raise ValueError("attempt status must preserve reservation replay state")
        return self


class UnderstandingSucceeded(ContractModel):
    outcome: Literal["succeeded"] = "succeeded"
    result: UnderstandingResult
    entities: tuple[EntityValue, ...] = ()
    attempts: Annotated[tuple[ModelAttemptRecord, ...], Field(min_length=1, max_length=2)]
    usage: ModelUsageTotals

    @model_validator(mode="after")
    def validate_attempt_count(self) -> UnderstandingSucceeded:
        if self.result.model_calls_used != len(self.attempts):
            raise ValueError("understanding call count must match reserved attempts")
        if self.attempts[-1].status != ModelCallAttemptStatus.COMPLETED:
            raise ValueError("successful understanding must end in a completed attempt")
        call_numbers = tuple(attempt.reservation.call_number for attempt in self.attempts)
        if call_numbers != tuple(range(1, len(self.attempts) + 1)):
            raise ValueError("understanding attempts must use consecutive reservations")
        scope = (self.result.meta.tenant_id, self.result.meta.run_id)
        if any(
            (attempt.reservation.tenant_id, attempt.reservation.run_id) != scope
            for attempt in self.attempts
        ):
            raise ValueError("understanding attempt is outside the artifact scope")
        if any((entity.meta.tenant_id, entity.meta.run_id) != scope for entity in self.entities):
            raise ValueError("understanding entity is outside the artifact scope")
        actual_entity_refs = tuple(
            entity_ref for intent in self.result.intents for entity_ref in intent.entities
        )
        expected_entity_refs = tuple(entity.to_ref() for entity in self.entities)
        if actual_entity_refs != expected_entity_refs:
            raise ValueError("understanding result must reference exactly its entity artifacts")
        expected_usage = ModelUsageTotals.from_calls(
            tuple(
                attempt.usage
                for attempt in self.attempts
                if attempt.usage is not None
            )
        )
        if self.usage != expected_usage:
            raise ValueError("understanding usage must equal its attempt usage")
        return self


class UnderstandingFailedClosed(ContractModel):
    outcome: Literal["failed_closed"] = "failed_closed"
    reason: UnderstandingFailureReason
    attempts: Annotated[tuple[ModelAttemptRecord, ...], Field(max_length=2)] = ()
    usage: ModelUsageTotals = ModelUsageTotals()

    @model_validator(mode="after")
    def validate_failure(self) -> UnderstandingFailedClosed:
        if any(
            attempt.status == ModelCallAttemptStatus.COMPLETED
            for attempt in self.attempts
        ):
            raise ValueError("fail-closed outcome cannot contain a completed attempt")
        expected_usage = ModelUsageTotals.from_calls(
            tuple(
                attempt.usage
                for attempt in self.attempts
                if attempt.usage is not None
            )
        )
        if self.usage != expected_usage:
            raise ValueError("fail-closed usage must equal its attempt usage")
        return self


type UnderstandingRuntimeOutcome = UnderstandingSucceeded | UnderstandingFailedClosed
type AttemptIdFactory = Callable[[RunContext, int], str]
type Clock = Callable[[], datetime]


def _system_clock() -> datetime:
    return datetime.now(tz=UTC)


def _attempt_id(context: RunContext, attempt_number: int) -> str:
    digest = fingerprint_text(
        "\x1f".join(
            (
                context.tenant_id,
                context.run_id,
                context.turn_fingerprint,
                str(attempt_number),
            )
        )
    )
    return f"model-call-{attempt_number}-{digest[:32]}"


_MAX_REPORTED_REJECTIONS = 5


def _rejection_summary(error: ValidationError) -> str:
    """Name what the schema refused, in the schema's own terms.

    Only the field path and the validator's message are reported. The rejected
    values are deliberately left out: they add length without telling the model
    anything it does not already have, and the summary is meant to be a
    deterministic function of the contract, not a transcript of the output.
    """

    problems: list[str] = []
    for item in error.errors(include_url=False)[:_MAX_REPORTED_REJECTIONS]:
        location = ".".join(str(part) for part in item.get("loc", ())) or "output"
        message = str(item.get("msg", "is invalid"))
        problems.append(f"{location}: {message}")
    if not problems:
        problems.append("output: does not satisfy the understanding contract")
    summary = (
        "The previous attempt was rejected by the understanding contract. "
        + " | ".join(problems)
    )
    return summary[:2_000]


class UnderstandingRuntime:
    """Bounded inference orchestrator; output can suggest, never authorize."""

    def __init__(
        self,
        *,
        gateway: ModelGateway,
        reservations: ModelCallReservationPort,
        clock: Clock = _system_clock,
        attempt_id_factory: AttemptIdFactory = _attempt_id,
    ) -> None:
        self._gateway = gateway
        self._reservations = reservations
        self._clock = clock
        self._attempt_id_factory = attempt_id_factory
        self._schema_json = canonical_understanding_schema_json()
        self._schema_ref = understanding_schema_ref()

    def understand(self, context: RunContext, text: str) -> UnderstandingRuntimeOutcome:
        attempts: list[ModelAttemptRecord] = []
        model_input_fingerprint = fingerprint_text(text)
        if context.model_input_fingerprint != model_input_fingerprint:
            return self._failure(
                UnderstandingFailureReason.MODEL_INPUT_BINDING_MISMATCH,
                attempts,
            )
        repair_of_attempt_id: str | None = None
        repair_feedback: str | None = None
        saw_invalid_output = False

        for attempt_number in range(1, context.limits.max_model_calls + 1):
            attempt_id = self._attempt_id_factory(context, attempt_number)
            reserved_at = self._clock()
            remaining_seconds = (
                context.deadline_at - reserved_at.astimezone(UTC)
            ).total_seconds()
            if remaining_seconds < 0.1:
                return self._failure(
                    UnderstandingFailureReason.DEADLINE_EXPIRED,
                    attempts,
                )
            try:
                reservation = self._reservations.reserve_call(
                    tenant_id=context.tenant_id,
                    run_id=context.run_id,
                    attempt_id=attempt_id,
                    max_calls=context.limits.max_model_calls,
                    reserved_at=reserved_at,
                )
            except ModelCallBudgetExceeded:
                return self._failure(
                    UnderstandingFailureReason.MODEL_CALL_BUDGET_EXHAUSTED,
                    attempts,
                )
            if reservation.replayed:
                attempts.append(
                    ModelAttemptRecord(
                        reservation=reservation,
                        status=ModelCallAttemptStatus.RESERVATION_REPLAYED,
                    )
                )
                return self._failure(
                    UnderstandingFailureReason.RESERVATION_REPLAYED,
                    attempts,
                )
            if (
                reservation.tenant_id != context.tenant_id
                or reservation.run_id != context.run_id
                or reservation.attempt_id != attempt_id
                or reservation.call_number != attempt_number
            ):
                attempts.append(
                    ModelAttemptRecord(
                        reservation=reservation,
                        status=ModelCallAttemptStatus.RESERVATION_REJECTED,
                    )
                )
                return self._failure(
                    UnderstandingFailureReason.RESERVATION_REJECTED,
                    attempts,
                )

            request = StructuredModelRequest(
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                turn_fingerprint=context.turn_fingerprint,
                model_input_fingerprint=model_input_fingerprint,
                attempt_id=attempt_id,
                attempt_number=attempt_number,
                model_profile_ref=context.dependency_lock.model_profile,
                prompt_ref=context.dependency_lock.prompt_bundle,
                output_schema_ref=self._schema_ref,
                output_schema_json=self._schema_json,
                input_text=text,
                timeout_seconds=min(120.0, remaining_seconds),
                repair_of_attempt_id=repair_of_attempt_id,
                repair_feedback=repair_feedback,
            )
            try:
                response = self._invoke_gateway_observed(
                    request,
                    context=context,
                    attempt_number=attempt_number,
                )
            except Exception:
                attempts.append(
                    ModelAttemptRecord(
                        reservation=reservation,
                        status=ModelCallAttemptStatus.GATEWAY_ERROR,
                    )
                )
                repair_of_attempt_id = attempt_id
                # The gateway failed before producing output, so there is no
                # rejection to report - only the same request to make again.
                repair_feedback = None
                continue

            if self._clock().astimezone(UTC) >= context.deadline_at:
                attempts.append(
                    ModelAttemptRecord(
                        reservation=reservation,
                        status=ModelCallAttemptStatus.DEADLINE_EXPIRED,
                        usage=response.usage,
                    )
                )
                return self._failure(
                    UnderstandingFailureReason.DEADLINE_EXPIRED,
                    attempts,
                )

            try:
                parsed = UnderstandingModelOutput.model_validate_json(
                    response.output_json,
                    strict=True,
                )
            except ValidationError as exc:
                attempts.append(
                    ModelAttemptRecord(
                        reservation=reservation,
                        status=ModelCallAttemptStatus.INVALID_OUTPUT,
                        usage=response.usage,
                    )
                )
                saw_invalid_output = True
                repair_of_attempt_id = attempt_id
                repair_feedback = _rejection_summary(exc)
                continue

            attempts.append(
                ModelAttemptRecord(
                    reservation=reservation,
                    status=ModelCallAttemptStatus.COMPLETED,
                    usage=response.usage,
                )
            )
            return self._success(
                context,
                parsed,
                tuple(attempts),
                model_input_fingerprint=model_input_fingerprint,
            )

        reason = (
            UnderstandingFailureReason.MALFORMED_OUTPUT
            if saw_invalid_output
            else UnderstandingFailureReason.GATEWAY_UNAVAILABLE
        )
        return self._failure(reason, attempts)

    def _invoke_gateway_observed(
        self,
        request: StructuredModelRequest,
        *,
        context: RunContext,
        attempt_number: int,
    ) -> StructuredModelResponse:
        recorder = get_flow_recorder()
        if recorder is None:
            return self._gateway.invoke(request)
        parent = current_trace() or new_trace()
        fields = {
            "tenant_id": context.tenant_id,
            "run_id": context.run_id,
            "attempt": attempt_number,
            "model_call_count": 1,
            "dependency_fingerprint": context.dependency_lock.canonical_fingerprint(),
        }
        with recorder.stage(
            event="model.call",
            stage="understand",
            trace=parent,
            fields=fields,
        ):
            response = self._gateway.invoke(request)
        usage = response.usage
        recorder.emit(
            event="model.call.usage",
            stage="understand",
            status="completed",
            trace=parent,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            attempt=attempt_number,
            model_call_count=1,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            cost_microunits=usage.cost_microunits,
            dependency_fingerprint=context.dependency_lock.canonical_fingerprint(),
        )
        return response

    @staticmethod
    def _usage(attempts: tuple[ModelAttemptRecord, ...]) -> ModelUsageTotals:
        return ModelUsageTotals.from_calls(
            tuple(attempt.usage for attempt in attempts if attempt.usage is not None)
        )

    def _success(
        self,
        context: RunContext,
        parsed: UnderstandingModelOutput,
        attempts: tuple[ModelAttemptRecord, ...],
        *,
        model_input_fingerprint: Fingerprint,
    ) -> UnderstandingSucceeded:
        created_at = self._clock()
        entity_artifacts: list[EntityValue] = []
        hypotheses: list[IntentHypothesis] = []
        for intent_index, intent in enumerate(parsed.intents, start=1):
            entity_refs = []
            for entity_index, entity in enumerate(intent.entities, start=1):
                artifact = EntityValue(
                    meta=self._meta(
                        context,
                        "entity",
                        intent_index,
                        entity_index,
                        created_at=created_at,
                    ),
                    name=entity.name,
                    value=entity.value,
                )
                entity_artifacts.append(artifact)
                entity_refs.append(artifact.to_ref())
            hypotheses.append(
                IntentHypothesis(
                    meta=self._meta(
                        context,
                        "intent",
                        intent_index,
                        created_at=created_at,
                    ),
                    intent_id=intent.intent_id,
                    confidence=intent.confidence,
                    explicit_action_requested=intent.explicit_action_requested,
                    entities=tuple(entity_refs),
                    missing_fields=intent.missing_fields,
                )
            )
        result = UnderstandingResult(
            meta=self._meta(context, "understanding", created_at=created_at).model_copy(
                update={"schema_version": "2.0"}
            ),
            turn_fingerprint=context.turn_fingerprint,
            model_input_fingerprint=model_input_fingerprint,
            language=parsed.language,
            semantic_status=parsed.semantic_status,
            intents=tuple(hypotheses),
            model_profile_ref=context.dependency_lock.model_profile,
            prompt_ref=context.dependency_lock.prompt_bundle,
            model_calls_used=len(attempts),
        )
        return UnderstandingSucceeded(
            result=result,
            entities=tuple(entity_artifacts),
            attempts=attempts,
            usage=self._usage(attempts),
        )

    @staticmethod
    def _failure(
        reason: UnderstandingFailureReason,
        attempts: list[ModelAttemptRecord],
    ) -> UnderstandingFailedClosed:
        frozen_attempts = tuple(attempts)
        return UnderstandingFailedClosed(
            reason=reason,
            attempts=frozen_attempts,
            usage=UnderstandingRuntime._usage(frozen_attempts),
        )

    @staticmethod
    def _meta(
        context: RunContext,
        kind: str,
        *indexes: int,
        created_at: datetime,
    ) -> ArtifactMeta:
        suffix = "-".join(str(index) for index in indexes)
        seed = "\x1f".join(
            (
                context.tenant_id,
                context.run_id,
                context.turn_fingerprint,
                kind,
                suffix,
            )
        )
        return ArtifactMeta(
            artifact_id=f"{kind}-{fingerprint_text(seed)[:32]}",
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=created_at,
        )
