from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from intent_platform.application.action_pipeline import (
    ActionPipelineDisposition,
    ActionPipelineOutcome,
    ActionSourceKind,
)
from intent_platform.application.read_only_runtime import (
    ReadOnlyRuntimeCompleted,
    ReadOnlyRuntimeOutcome,
)
from intent_platform.domain.base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    ReasonCode,
    VersionedRef,
)
from intent_platform.domain.context import ModelInputMode, RunContext
from intent_platform.domain.decisions import (
    MarkOperatorRequiredArgs,
    aggregate_verification_decision,
)
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    IntentId,
    ReadCallStatus,
    RiskLevel,
    SemanticStatus,
    VerificationDecision,
)
from intent_platform.domain.invariants import assert_understanding_budget

DisplayText = Annotated[str, StringConstraints(min_length=1, max_length=8_000)]
CurrentTurnAuditText = Annotated[
    str,
    StringConstraints(min_length=1, max_length=12_000),
]


class RunUsageAudit(ContractModel):
    input_tokens: Annotated[int, Field(ge=0)] = 0
    output_tokens: Annotated[int, Field(ge=0)] = 0
    total_tokens: Annotated[int, Field(ge=0)] = 0
    latency_ms: Annotated[int, Field(ge=0)] = 0
    cost_microunits: Annotated[int, Field(ge=0)] = 0
    max_parallel_reads_observed: Annotated[int, Field(ge=0, le=4)] = 0
    parallel_reads_observation_recorded: bool = False


class UnderstoodIntentAudit(ContractModel):
    intent_id: IntentId
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]
    explicit_action_requested: bool
    missing_fields: tuple[str, ...] = ()


class UnderstandingAudit(ContractModel):
    """What the model inferred. It is never authority, only a recorded reading."""

    outcome: Literal["succeeded", "failed_closed"]
    language: str | None = None
    semantic_status: SemanticStatus | None = None
    intents: Annotated[tuple[UnderstoodIntentAudit, ...], Field(max_length=3)] = ()
    model_calls_used: Annotated[int, Field(ge=0)] = 0
    usage: RunUsageAudit = RunUsageAudit()
    failure_reason: str | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> UnderstandingAudit:
        if self.outcome == "failed_closed":
            if self.intents:
                raise ValueError("a fail-closed understanding cannot record intents")
            if self.failure_reason is None:
                raise ValueError("a fail-closed understanding requires its reason")
        elif self.failure_reason is not None:
            raise ValueError("a successful understanding cannot record a failure reason")
        return self


class EvidenceAudit(ContractModel):
    """Evidence is referenced by id and classification, never by raw value."""

    evidence_id: OpaqueId
    intent_id: IntentId
    source_ref: VersionedRef
    classification: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    resource_id: OpaqueId
    source_revision: Annotated[int, Field(ge=0)]
    fact_count: Annotated[int, Field(ge=0)]


class ReadCallAudit(ContractModel):
    call_id: OpaqueId
    intent_id: IntentId
    tool_ref: VersionedRef
    status: ReadCallStatus
    error_code: str | None = None
    evidence_ids: tuple[OpaqueId, ...] = ()
    duration_ms: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def validate_result_semantics(self) -> ReadCallAudit:
        if self.status == ReadCallStatus.COMPLETED:
            if not self.evidence_ids:
                raise ValueError("a completed read requires recorded Evidence")
            if self.error_code is not None:
                raise ValueError("a completed read cannot contain an error")
            return self
        if self.status == ReadCallStatus.INSUFFICIENT:
            if not self.error_code:
                raise ValueError("an insufficient read requires an error code")
            return self
        if self.status in {
            ReadCallStatus.FAILED,
            ReadCallStatus.CANCELLED,
            ReadCallStatus.SUPERSEDED,
        }:
            if not self.error_code:
                raise ValueError("an unsuccessful read requires an error code")
            if self.evidence_ids:
                raise ValueError("an unsuccessful read cannot supply Evidence")
            return self
        raise ValueError("a recorded read result must be terminal")


class IntentVerificationAudit(ContractModel):
    intent_id: IntentId
    decision: VerificationDecision
    reason_codes: Annotated[tuple[ReasonCode, ...], Field(min_length=1)]
    evidence_ids: tuple[OpaqueId, ...] = ()
    action_allowed: bool = False

    @model_validator(mode="after")
    def validate_action_flag(self) -> IntentVerificationAudit:
        if self.action_allowed and self.decision != VerificationDecision.APPROVED:
            raise ValueError("an action can be allowed only by an approved verification")
        if self.action_allowed and not self.evidence_ids:
            raise ValueError("an allowed action requires recorded Evidence")
        return self


class VerificationAudit(ContractModel):
    verifier_ref: VersionedRef
    aggregate_decision: VerificationDecision
    intent_results: Annotated[
        tuple[IntentVerificationAudit, ...], Field(min_length=1, max_length=3)
    ]

    @model_validator(mode="after")
    def validate_decisions(self) -> VerificationAudit:
        intent_ids = tuple(item.intent_id for item in self.intent_results)
        if len(intent_ids) != len(set(intent_ids)):
            raise ValueError("verification audit cannot repeat an intent")
        expected_aggregate = aggregate_verification_decision(
            tuple(item.decision for item in self.intent_results)
        )
        if self.aggregate_decision != expected_aggregate:
            raise ValueError("aggregate verification decision is inconsistent")
        return self


class AuthorizationAudit(ContractModel):
    """Why the platform allowed, refused, or deferred the proposed action."""

    proposal_id: OpaqueId
    intent_id: IntentId
    action: ActionName
    risk_level: RiskLevel
    decision: AuthorizationDecision
    reason_codes: Annotated[tuple[ReasonCode, ...], Field(min_length=1)]
    policy_refs: Annotated[tuple[VersionedRef, ...], Field(min_length=1)]
    emergency_deny_epoch: Annotated[int, Field(ge=0)]
    command_id: OpaqueId | None = None


class RunAudit(ContractModel):
    """One run's inspectable trace, projected once at write time.

    The inspector must never re-derive a decision from stored domain artifacts,
    and it must never show a raw Evidence value. This projection is the exact
    allowlist the admin surface may render.
    """

    disposition: ActionPipelineDisposition | None = None
    reason_code: ReasonCode
    # This is the sealed current turn only.  Contextual model input may also
    # contain bounded history, but history is deliberately excluded from the
    # persisted admin audit projection.
    raw_input: CurrentTurnAuditText
    # Older run records may omit this pair. New runs always persist it so the
    # decision is tied to the exact bytes sent to Understanding without copying
    # conversation history into the audit.
    model_input_mode: ModelInputMode | None = None
    model_input_fingerprint: Fingerprint | None = None
    understanding: UnderstandingAudit
    reads: Annotated[tuple[ReadCallAudit, ...], Field(max_length=4)] = ()
    evidence: Annotated[tuple[EvidenceAudit, ...], Field(max_length=32)] = ()
    verification: VerificationAudit | None = None
    authorization: AuthorizationAudit | None = None
    response_text: DisplayText | None = None

    @model_validator(mode="after")
    def validate_audit(self) -> RunAudit:
        if (self.model_input_mode is None) != (self.model_input_fingerprint is None):
            raise ValueError("audit model input mode and fingerprint must move together")
        if self.understanding.outcome == "failed_closed" and self.verification is not None:
            raise ValueError("a fail-closed understanding cannot carry a verification")
        authorization = self.authorization
        if self.disposition in {None, ActionPipelineDisposition.NO_ACTION}:
            if authorization is not None:
                raise ValueError("a no-action audit cannot carry an authorization")
            return self
        if authorization is None:
            raise ValueError("an action audit must record its authorization")
        if self.disposition == ActionPipelineDisposition.DENIED:
            if authorization.decision in {
                AuthorizationDecision.ALLOWED,
                AuthorizationDecision.APPROVAL_REQUIRED,
            }:
                raise ValueError("a denied disposition contradicts its authorization")
            if authorization.command_id is not None:
                raise ValueError("a denied action cannot name a command")
        elif self.disposition == ActionPipelineDisposition.APPROVAL_REQUIRED:
            if authorization.decision != AuthorizationDecision.APPROVAL_REQUIRED:
                raise ValueError("approval disposition contradicts its authorization")
            if authorization.command_id is not None:
                raise ValueError("an approval-pending action cannot name a command")
        elif self.disposition == ActionPipelineDisposition.COMMIT_REFUSED:
            if authorization.decision != AuthorizationDecision.ALLOWED:
                raise ValueError("a refused commit requires an allowed authorization")
            if authorization.command_id is not None:
                raise ValueError("a refused commit cannot attest a persisted command")
        elif self.disposition == ActionPipelineDisposition.ENQUEUED:
            if authorization.decision != AuthorizationDecision.ALLOWED:
                raise ValueError("an enqueued disposition requires allowed authorization")
            if authorization.command_id is None:
                raise ValueError("an enqueued action must name its persisted command")
        return self


def build_run_audit(
    *,
    context: RunContext,
    current_turn_input: str,
    reason_code: ReasonCode,
    runtime: ReadOnlyRuntimeOutcome | None,
    action: ActionPipelineOutcome | None = None,
) -> RunAudit:
    """Project one run into the exact shape the inspector is allowed to show.

    ``current_turn_input`` names the immutable sealed turn rather than the
    model request.  Keeping those concepts separate prevents a future
    contextual request envelope from copying conversation history into the
    durable audit projection.
    """

    model_input_mode = context.model_input_mode
    model_input_fingerprint = context.model_input_fingerprint
    if model_input_mode is None or model_input_fingerprint is None:
        raise ValueError("run audit requires a bound model input")
    if runtime is not None and (
        runtime.tenant_id != context.tenant_id
        or runtime.run_id != context.run_id
        or runtime.scenario_ref != context.scenario_ref
    ):
        raise ValueError("run audit runtime is outside the exact run scope")
    if action is not None and (
        action.tenant_id != context.tenant_id
        or action.run_id != context.run_id
        or action.run_fence.tenant_id != context.tenant_id
        or action.run_fence.conversation_id != context.conversation_id
        or action.run_fence.turn_id != context.turn_id
        or action.run_fence.run_id != context.run_id
        or action.run_fence.conversation_revision != context.conversation_revision
    ):
        raise ValueError("run audit action is outside the exact run scope")
    if action is not None and action.proposal is not None:
        if not isinstance(runtime, ReadOnlyRuntimeCompleted):
            raise ValueError("run audit action requires a completed runtime source")
        if action.source_kind == ActionSourceKind.RUNTIME_VERIFICATION:
            if (
                action.source_verification_ref
                != runtime.outcome.verification.to_ref()
            ):
                raise ValueError("run audit action uses another runtime verification")
            _assert_runtime_action_derivation(action, runtime)
        elif action.source_kind == ActionSourceKind.CLARIFICATION_HANDOFF:
            _assert_exact_clarification_handoff_source(action)
        else:
            raise ValueError("run audit action is missing its typed source")

    if runtime is None or not isinstance(runtime, ReadOnlyRuntimeCompleted):
        return RunAudit(
            disposition=action.disposition if action is not None else None,
            reason_code=reason_code,
            raw_input=current_turn_input,
            model_input_mode=model_input_mode,
            model_input_fingerprint=model_input_fingerprint,
            understanding=_failed_understanding(runtime),
        )

    understanding = runtime.understanding
    result = understanding.result
    assert_understanding_budget(context, result)
    evidence_items = (
        runtime.read_execution.evidence_items if runtime.read_execution is not None else ()
    )
    return RunAudit(
        disposition=action.disposition if action is not None else None,
        reason_code=reason_code,
        raw_input=current_turn_input,
        model_input_mode=model_input_mode,
        model_input_fingerprint=model_input_fingerprint,
        understanding=UnderstandingAudit(
            outcome="succeeded",
            language=result.language,
            semantic_status=result.semantic_status,
            intents=tuple(
                UnderstoodIntentAudit(
                    intent_id=intent.intent_id,
                    confidence=intent.confidence,
                    explicit_action_requested=intent.explicit_action_requested,
                    missing_fields=intent.missing_fields,
                )
                for intent in result.intents
            ),
            model_calls_used=result.model_calls_used,
            usage=RunUsageAudit(
                input_tokens=understanding.usage.input_tokens,
                output_tokens=understanding.usage.output_tokens,
                total_tokens=understanding.usage.total_tokens,
                latency_ms=understanding.usage.latency_ms,
                cost_microunits=understanding.usage.cost_microunits,
                max_parallel_reads_observed=(
                    runtime.read_execution.reservation.parallel_reads_observed
                    if runtime.read_execution is not None
                    else 0
                ),
                parallel_reads_observation_recorded=True,
            ),
        ),
        reads=tuple(
            ReadCallAudit(
                call_id=call.call_id,
                intent_id=_intent_of(call.call_id, runtime),
                tool_ref=call.tool_ref,
                status=call.status,
                error_code=call.error_code,
                evidence_ids=tuple(ref.artifact_id for ref in call.evidence_refs),
                duration_ms=call.duration_ms,
            )
            for call in (
                runtime.read_execution.results if runtime.read_execution is not None else ()
            )
        ),
        evidence=tuple(
            EvidenceAudit(
                evidence_id=item.evidence_id,
                intent_id=item.intent_id,
                source_ref=item.source_ref,
                classification=item.classification,
                resource_id=item.resource_id,
                source_revision=item.source_revision,
                fact_count=len(item.facts),
            )
            for item in evidence_items
        ),
        verification=VerificationAudit(
            verifier_ref=runtime.outcome.verification.verifier_ref,
            aggregate_decision=runtime.outcome.verification.aggregate_decision,
            intent_results=tuple(
                IntentVerificationAudit(
                    intent_id=item.intent_id,
                    decision=item.decision,
                    reason_codes=item.reason_codes,
                    evidence_ids=tuple(ref.artifact_id for ref in item.evidence_refs),
                    action_allowed=item.action_allowed,
                )
                for item in runtime.outcome.verification.intent_results
            ),
        ),
        authorization=_authorization_audit(action),
        response_text=runtime.outcome.response.text,
    )


def _failed_understanding(runtime: ReadOnlyRuntimeOutcome | None) -> UnderstandingAudit:
    reason = "read_only_runtime_did_not_complete"
    usage = RunUsageAudit()
    if runtime is not None and not isinstance(runtime, ReadOnlyRuntimeCompleted):
        reason = runtime.understanding.reason.value
        usage = RunUsageAudit(
            input_tokens=runtime.understanding.usage.input_tokens,
            output_tokens=runtime.understanding.usage.output_tokens,
            total_tokens=runtime.understanding.usage.total_tokens,
            latency_ms=runtime.understanding.usage.latency_ms,
            cost_microunits=runtime.understanding.usage.cost_microunits,
            max_parallel_reads_observed=0,
            parallel_reads_observation_recorded=True,
        )
    return UnderstandingAudit(
        outcome="failed_closed",
        failure_reason=reason,
        usage=usage,
    )


def _assert_exact_clarification_handoff_source(action: ActionPipelineOutcome) -> None:
    proposal = action.proposal
    source = action.source_verification_ref
    if proposal is None or source is None:
        raise ValueError("clarification handoff audit is missing source artifacts")
    arguments = proposal.arguments
    if (
        proposal.action != ActionName.MARK_OPERATOR_REQUIRED
        or proposal.intent_id != IntentId.HUMAN_OPERATOR
        or not isinstance(arguments, MarkOperatorRequiredArgs)
        or arguments.reason_code != "clarification_attempts_exhausted"
        or source.artifact_kind != "verification_result"
        or not source.artifact_id.startswith("verification-clarification-handoff-")
        or len(proposal.evidence_refs) != 1
        or not proposal.evidence_refs[0].artifact_id.startswith(
            "evidence-clarification-handoff-"
        )
    ):
        raise ValueError("run audit action is not an exact clarification handoff")


def _assert_runtime_action_derivation(
    action: ActionPipelineOutcome,
    runtime: ReadOnlyRuntimeCompleted,
) -> None:
    proposal = action.proposal
    if proposal is None:
        raise ValueError("runtime action audit is missing its proposal")
    matches = tuple(
        result
        for result in runtime.outcome.verification.intent_results
        if result.intent_id == proposal.intent_id
    )
    if (
        len(matches) != 1
        or matches[0].decision != VerificationDecision.APPROVED
        or matches[0].evidence_refs != proposal.evidence_refs
    ):
        raise ValueError("run audit proposal is not derived from runtime verification")
    source_result = matches[0]
    if proposal.action == ActionName.MARK_OPERATOR_REQUIRED:
        arguments = proposal.arguments
        if (
            proposal.intent_id
            not in {IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR}
            or not isinstance(arguments, MarkOperatorRequiredArgs)
            or arguments.reason_code != source_result.reason_codes[0]
        ):
            raise ValueError("run audit operator action changed verification semantics")
    elif proposal.action == ActionName.REQUEST_BONUS:
        if (
            proposal.intent_id != IntentId.BONUS_REQUEST
            or source_result.reason_codes
            != ("bonus.eligible_request_not_submitted",)
        ):
            raise ValueError("run audit bonus action changed eligibility semantics")
    else:
        raise ValueError("run audit action is outside the exact action allowlist")


def _authorization_audit(action: ActionPipelineOutcome | None) -> AuthorizationAudit | None:
    if action is None or action.proposal is None or action.authorization is None:
        return None
    return AuthorizationAudit(
        proposal_id=action.proposal.proposal_id,
        intent_id=action.proposal.intent_id,
        action=action.proposal.action,
        risk_level=action.authorization.risk_level,
        decision=action.authorization.decision,
        reason_codes=action.authorization.reason_codes,
        policy_refs=action.authorization.policy_refs,
        emergency_deny_epoch=action.authorization.emergency_deny_epoch,
        command_id=action.command.command_id if action.command is not None else None,
    )


def _intent_of(call_id: str, runtime: ReadOnlyRuntimeCompleted) -> IntentId:
    """Read ownership lives on the planned contract, not on the call result."""

    batch = runtime.read_batch
    if batch is None:
        return IntentId.UNKNOWN
    contract = next(
        (item for item in batch.contracts if item.call_id == call_id),
        None,
    )
    return IntentId.UNKNOWN if contract is None else contract.intent_id
