from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from intent_platform.application.action_pipeline import ActionPreviewDisposition
from intent_platform.application.ingress import IngressDisposition, IngressResult
from intent_platform.application.simulator import (
    SimulationHistoryMessage,
    SimulationMessageRole,
    SimulationRequest,
    SimulationTurnMessage,
    SimulatorRun,
)
from intent_platform.domain.base import VersionedRef
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    IntentId,
    ReadCallStatus,
    SemanticStatus,
    VerificationDecision,
)

IngressKey = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$"),
]
MessageText = Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
ResponseId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=160),
]


class StrictApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class IngressMessageRequest(StrictApiModel):
    source_event_id: IngressKey
    conversation_key: IngressKey
    idempotency_key: IngressKey
    message_text: MessageText

    @field_validator("message_text")
    @classmethod
    def validate_message_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message_text cannot be blank")
        if any(ord(character) < 32 and character not in "\t\n\r" for character in value):
            raise ValueError("message_text contains unsupported control characters")
        return value


class IngressMessageResponse(StrictApiModel):
    disposition: IngressDisposition
    receipt_id: ResponseId
    message_id: ResponseId
    conversation_id: ResponseId

    @classmethod
    def from_result(cls, result: IngressResult) -> IngressMessageResponse:
        return cls.model_validate(result.model_dump(mode="python"))


class HealthResponse(StrictApiModel):
    status: str


class PublicConfigResponse(StrictApiModel):
    environment: str
    ingress_source: str
    ingress_max_request_bytes: int
    simulator_max_request_bytes: int
    mongo_database: str
    openai_configured: bool
    openai_model: str


class ApiErrorResponse(StrictApiModel):
    code: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,79}$")]
    detail: Annotated[str, StringConstraints(min_length=1, max_length=240)]


class AdminSimulationHistoryMessage(StrictApiModel):
    role: Literal["user", "assistant"]
    text: MessageText


class AdminSimulationTurnMessage(StrictApiModel):
    message_id: IngressKey
    text: MessageText


class AdminSimulationRunRequest(StrictApiModel):
    simulation_id: IngressKey
    conversation_key: IngressKey
    history: Annotated[
        tuple[AdminSimulationHistoryMessage, ...],
        Field(max_length=10),
    ] = ()
    turn_messages: Annotated[
        tuple[AdminSimulationTurnMessage, ...],
        Field(min_length=1, max_length=10),
    ]

    @field_validator("history", "turn_messages", mode="before")
    @classmethod
    def accept_json_arrays(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    def to_application(self) -> SimulationRequest:
        return SimulationRequest(
            simulation_id=self.simulation_id,
            conversation_key=self.conversation_key,
            history=tuple(
                SimulationHistoryMessage(
                    role=SimulationMessageRole(item.role),
                    text=item.text,
                )
                for item in self.history
            ),
            turn_messages=tuple(
                SimulationTurnMessage(message_id=item.message_id, text=item.text)
                for item in self.turn_messages
            ),
        )


class SimulatorUsageTrace(StrictApiModel):
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    total_tokens: int
    latency_ms: int
    cost_microunits: int


class SimulatorIntentTrace(StrictApiModel):
    intent_id: IntentId
    confidence: float
    explicit_action_requested: bool
    missing_fields: tuple[str, ...]


class SimulatorUnderstandingTrace(StrictApiModel):
    outcome: Literal["succeeded", "failed_closed"]
    language: str | None = None
    semantic_status: SemanticStatus | None = None
    intents: tuple[SimulatorIntentTrace, ...] = ()
    attempt_statuses: tuple[str, ...]
    usage: SimulatorUsageTrace
    failure_reason: str | None = None


class SimulatorReadTrace(StrictApiModel):
    call_id: ResponseId
    intent_id: IntentId
    tool_ref: VersionedRef
    status: ReadCallStatus
    error_code: str | None = None
    evidence_ids: tuple[ResponseId, ...] = ()


class SimulatorIntentResultTrace(StrictApiModel):
    intent_id: IntentId
    decision: VerificationDecision
    reason_codes: tuple[str, ...]
    evidence_ids: tuple[ResponseId, ...] = ()
    text: str
    action_executed: Literal[False] = False


class SimulatorActionPreviewTrace(StrictApiModel):
    """Proposal/policy trace; the simulator cannot cross the commit boundary."""

    dry_run: Literal[True]
    disposition: ActionPreviewDisposition
    reason_code: str
    action: ActionName | None = None
    authorization_decision: AuthorizationDecision | None = None
    proposal_id: ResponseId | None = None
    authorization_id: ResponseId | None = None
    commit_attempted: Literal[False]
    command_prepared: Literal[False]
    receipt_created: Literal[False]


class AdminSimulationRunResponse(StrictApiModel):
    tenant_id: ResponseId
    simulation_id: ResponseId
    run_id: ResponseId
    status: Literal["completed", "failed_closed"]
    scenario_ref: VersionedRef
    understanding: SimulatorUnderstandingTrace
    reads: tuple[SimulatorReadTrace, ...] = ()
    aggregate_decision: VerificationDecision | None = None
    partial: bool = False
    clarification_required: bool = False
    handoff_required: bool = False
    response_text: str | None = None
    intent_results: tuple[SimulatorIntentResultTrace, ...] = ()
    action_preview: SimulatorActionPreviewTrace | None = None

    @classmethod
    def from_result(cls, result: SimulatorRun) -> AdminSimulationRunResponse:
        runtime = result.runtime
        understanding = runtime.understanding
        understanding_trace = SimulatorUnderstandingTrace(
            outcome=understanding.outcome,
            language=(
                understanding.result.language
                if understanding.outcome == "succeeded"
                else None
            ),
            semantic_status=(
                understanding.result.semantic_status
                if understanding.outcome == "succeeded"
                else None
            ),
            intents=(
                tuple(
                    SimulatorIntentTrace(
                        intent_id=intent.intent_id,
                        confidence=intent.confidence,
                        explicit_action_requested=intent.explicit_action_requested,
                        missing_fields=intent.missing_fields,
                    )
                    for intent in understanding.result.intents
                )
                if understanding.outcome == "succeeded"
                else ()
            ),
            attempt_statuses=tuple(attempt.status.value for attempt in understanding.attempts),
            usage=SimulatorUsageTrace.model_validate(
                understanding.usage.model_dump(mode="python")
            ),
            failure_reason=(
                understanding.reason.value
                if understanding.outcome == "failed_closed"
                else None
            ),
        )
        if runtime.status == "failed_closed":
            return cls(
                tenant_id=result.context.tenant_id,
                simulation_id=result.simulation_id,
                run_id=result.context.run_id,
                status=runtime.status,
                scenario_ref=runtime.scenario_ref,
                understanding=understanding_trace,
            )

        reads: tuple[SimulatorReadTrace, ...] = ()
        if runtime.read_batch is not None and runtime.read_execution is not None:
            reads = tuple(
                SimulatorReadTrace(
                    call_id=call.call_id,
                    intent_id=contract.intent_id,
                    tool_ref=call.tool_ref,
                    status=read_result.status,
                    error_code=read_result.error_code,
                    evidence_ids=tuple(
                        evidence_ref.artifact_id
                        for evidence_ref in read_result.evidence_refs
                    ),
                )
                for call, contract, read_result in zip(
                    runtime.read_batch.plan.calls,
                    runtime.read_batch.contracts,
                    runtime.read_execution.results,
                    strict=True,
                )
            )
        response = runtime.outcome.response
        return cls(
            tenant_id=result.context.tenant_id,
            simulation_id=result.simulation_id,
            run_id=result.context.run_id,
            status=runtime.status,
            scenario_ref=runtime.scenario_ref,
            understanding=understanding_trace,
            reads=reads,
            aggregate_decision=response.aggregate_decision,
            partial=response.partial,
            clarification_required=response.clarification_required,
            handoff_required=response.handoff_required,
            response_text=response.text,
            intent_results=tuple(
                SimulatorIntentResultTrace(
                    intent_id=part.intent_id,
                    decision=part.decision,
                    reason_codes=part.reason_codes,
                    evidence_ids=tuple(ref.artifact_id for ref in part.evidence_refs),
                    text=part.text,
                    action_executed=part.action_executed,
                )
                for part in response.intent_parts
            ),
            action_preview=(
                SimulatorActionPreviewTrace(
                    dry_run=result.action_preview.dry_run,
                    disposition=result.action_preview.disposition,
                    reason_code=result.action_preview.reason_code,
                    action=(
                        result.action_preview.proposal.action
                        if result.action_preview.proposal is not None
                        else None
                    ),
                    authorization_decision=(
                        result.action_preview.authorization.decision
                        if result.action_preview.authorization is not None
                        else None
                    ),
                    proposal_id=(
                        result.action_preview.proposal.proposal_id
                        if result.action_preview.proposal is not None
                        else None
                    ),
                    authorization_id=(
                        result.action_preview.authorization.authorization_id
                        if result.action_preview.authorization is not None
                        else None
                    ),
                    commit_attempted=result.action_preview.commit_attempted,
                    command_prepared=result.action_preview.command_prepared,
                    receipt_created=result.action_preview.receipt_created,
                )
                if result.action_preview is not None
                else None
            ),
        )
