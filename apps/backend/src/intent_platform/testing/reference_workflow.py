from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from intent_platform.domain.base import fingerprint_artifact_refs
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    ActionProposal,
    AuthorizationRecord,
    VerificationResult,
    aggregate_verification_decision,
)
from intent_platform.domain.enums import ReadCallStatus, RunStatus
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.inference import UnderstandingResult
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_artifact_scope,
    assert_authorization_allows,
    assert_command_chain,
    assert_evidence_scope,
    assert_execution_ready,
    assert_proposal_supported,
    assert_read_plan_budget,
    assert_run_usage,
    assert_success_response_allowed,
    assert_understanding_budget,
    reserve_run_usage,
)
from intent_platform.domain.retrieval import ReadCallResult, ReadCallSpec, ReadPlan
from intent_platform.domain.run import RunUsage
from intent_platform.domain.state_machine import assert_run_transition


class ModelPort(Protocol):
    def understand(self, context: RunContext, text: str) -> UnderstandingResult: ...


class ReadToolPort(Protocol):
    def read(self, context: RunContext, call: ReadCallSpec) -> ReadCallResult: ...


class ExecutorPort(Protocol):
    def execute(
        self,
        context: RunContext,
        command: ActionCommand,
    ) -> ExecutionReceipt: ...


class ReferenceStep(StrEnum):
    UNDERSTAND = "understand"
    READ = "read"
    EVIDENCE = "evidence"
    VERIFY = "verify"
    PROPOSE = "propose"
    AUTHORIZE = "authorize"
    COMMAND = "command"
    RECEIPT = "receipt"


@dataclass(frozen=True, slots=True)
class ExecutionState:
    conversation_revision: int
    subject_revision: int
    emergency_deny_epoch: int


@dataclass(frozen=True, slots=True)
class ReferenceWorkflowScript:
    """Immutable in-memory stage outputs for the bounded P0 reference runner."""

    read_plan: ReadPlan
    evidence_items: tuple[EvidenceItem, ...]
    verification: VerificationResult
    proposal: ActionProposal | None = None
    authorization: AuthorizationRecord | None = None
    command: ActionCommand | None = None
    execution_state: ExecutionState | None = None


@dataclass(frozen=True, slots=True)
class ReferenceWorkflowOutcome:
    understanding: UnderstandingResult
    read_results: tuple[ReadCallResult, ...]
    evidence_items: tuple[EvidenceItem, ...]
    verification: VerificationResult
    proposal: ActionProposal | None
    authorization: AuthorizationRecord | None
    command: ActionCommand | None
    receipt: ExecutionReceipt | None
    statuses: tuple[RunStatus, ...]
    steps: tuple[ReferenceStep, ...]
    usage: RunUsage


class ReferenceWorkflowError(ValueError):
    pass


def run_reference_workflow(
    context: RunContext,
    text: str,
    *,
    now: datetime,
    model: ModelPort,
    read_tool: ReadToolPort,
    script: ReferenceWorkflowScript,
    executor: ExecutorPort | None = None,
) -> ReferenceWorkflowOutcome:
    """Execute the smallest complete, provider-neutral intent-to-action path.

    The script represents deterministic scenario/policy stage outputs. Ports still
    perform model, read, and execution calls, so the runner exercises the same
    trust boundaries that later adapters must implement.
    """

    if not text:
        raise ReferenceWorkflowError("reference workflow requires input text")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ReferenceWorkflowError("reference workflow time must be timezone-aware")
    if now > context.deadline_at:
        raise ReferenceWorkflowError("run deadline has expired")

    statuses = [RunStatus.CREATED]
    steps: list[ReferenceStep] = []
    usage = RunUsage(input_messages=1, input_characters=len(text))
    assert_run_usage(context, usage)

    def move(target: RunStatus) -> None:
        assert_run_transition(statuses[-1], target)
        statuses.append(target)

    steps.append(ReferenceStep.UNDERSTAND)
    understanding = model.understand(context, text)
    assert_understanding_budget(context, understanding)
    usage = reserve_run_usage(
        context,
        usage,
        model_calls=understanding.model_calls_used,
    )
    move(RunStatus.INFERRED)

    assert_read_plan_budget(context, script.read_plan)
    usage = reserve_run_usage(
        context,
        usage,
        read_tool_calls=len(script.read_plan.calls),
        parallel_reads_observed=script.read_plan.max_parallelism,
    )
    move(RunStatus.RETRIEVING)
    steps.append(ReferenceStep.READ)
    read_results = tuple(
        read_tool.read(context, call) for call in script.read_plan.calls
    )
    _validate_read_results(context, script.read_plan, read_results)

    steps.append(ReferenceStep.EVIDENCE)
    _validate_evidence(
        context,
        read_results,
        script.evidence_items,
        now,
    )
    move(RunStatus.EVIDENCE_READY)

    steps.append(ReferenceStep.VERIFY)
    _validate_verification(
        context,
        understanding,
        script.evidence_items,
        script.verification,
    )
    move(RunStatus.VERIFIED)

    steps.append(ReferenceStep.PROPOSE)
    if script.proposal is None:
        if any(result.action_allowed for result in script.verification.intent_results):
            raise ReferenceWorkflowError(
                "an action-allowed verification cannot complete without a proposal"
            )
        if script.authorization is not None or script.command is not None:
            raise ReferenceWorkflowError(
                "informational workflow cannot contain action-chain artifacts"
            )
        move(RunStatus.COMPLETED)
        return ReferenceWorkflowOutcome(
            understanding=understanding,
            read_results=read_results,
            evidence_items=script.evidence_items,
            verification=script.verification,
            proposal=None,
            authorization=None,
            command=None,
            receipt=None,
            statuses=tuple(statuses),
            steps=tuple(steps),
            usage=usage,
        )

    proposal = script.proposal
    assert_proposal_supported(
        context,
        script.verification,
        proposal,
        script.evidence_items,
        now,
    )
    move(RunStatus.PROPOSED)

    authorization = script.authorization
    if authorization is None:
        raise ReferenceWorkflowError("action workflow requires authorization")
    steps.append(ReferenceStep.AUTHORIZE)
    assert_authorization_allows(context, proposal, authorization, now)
    move(RunStatus.AUTHORIZED)

    command = script.command
    if command is None:
        raise ReferenceWorkflowError("authorized workflow requires a command")
    steps.append(ReferenceStep.COMMAND)
    assert_command_chain(
        context,
        script.verification,
        proposal,
        authorization,
        command,
        script.evidence_items,
        now,
    )
    usage = reserve_run_usage(context, usage, state_changing_actions=1)
    move(RunStatus.COMMAND_READY)

    if script.execution_state is None:
        raise ReferenceWorkflowError("action workflow requires current execution state")
    state = script.execution_state
    assert_execution_ready(
        context,
        script.verification,
        proposal,
        authorization,
        command,
        script.evidence_items,
        now,
        current_conversation_revision=state.conversation_revision,
        current_subject_revision=state.subject_revision,
        current_emergency_deny_epoch=state.emergency_deny_epoch,
    )
    move(RunStatus.EXECUTING)

    if executor is None:
        raise ReferenceWorkflowError("action workflow requires an executor")
    receipt = executor.execute(context, command)
    steps.append(ReferenceStep.RECEIPT)
    assert_success_response_allowed(
        context,
        script.verification,
        proposal,
        authorization,
        command,
        script.evidence_items,
        receipt,
        now,
        current_conversation_revision=state.conversation_revision,
        current_subject_revision=state.subject_revision,
        current_emergency_deny_epoch=state.emergency_deny_epoch,
    )
    move(RunStatus.COMPLETED)

    return ReferenceWorkflowOutcome(
        understanding=understanding,
        read_results=read_results,
        evidence_items=script.evidence_items,
        verification=script.verification,
        proposal=proposal,
        authorization=authorization,
        command=command,
        receipt=receipt,
        statuses=tuple(statuses),
        steps=tuple(steps),
        usage=usage,
    )


def _validate_read_results(
    context: RunContext,
    plan: ReadPlan,
    results: tuple[ReadCallResult, ...],
) -> None:
    if len(results) != len(plan.calls):
        raise ReferenceWorkflowError("read result count does not match the plan")
    for call, result in zip(plan.calls, results, strict=True):
        assert_artifact_scope(context, result)
        if result.call_id != call.call_id or result.tool_ref != call.tool_ref:
            raise ReferenceWorkflowError("read result does not match its planned call")
        if result.status != ReadCallStatus.COMPLETED:
            raise ReferenceWorkflowError("reference workflow requires completed reads")


def _validate_evidence(
    context: RunContext,
    results: tuple[ReadCallResult, ...],
    evidence_items: tuple[EvidenceItem, ...],
    now: datetime,
) -> None:
    if not evidence_items:
        raise ReferenceWorkflowError("reference workflow requires Evidence")
    for item in evidence_items:
        assert_evidence_scope(context, item, now)
    returned_refs = tuple(
        evidence_ref
        for result in results
        for evidence_ref in result.evidence_refs
    )
    actual_refs = tuple(item.to_ref() for item in evidence_items)
    if (
        len(returned_refs) != len(actual_refs)
        or len(returned_refs) != len(set(returned_refs))
        or set(returned_refs) != set(actual_refs)
    ):
        raise ReferenceWorkflowError(
            "read results must reference exactly the supplied Evidence"
        )


def _validate_verification(
    context: RunContext,
    understanding: UnderstandingResult,
    evidence_items: tuple[EvidenceItem, ...],
    verification: VerificationResult,
) -> None:
    assert_artifact_scope(context, verification, *verification.intent_results)
    if verification.verifier_ref not in context.dependency_lock.verifiers:
        raise InvariantViolation("verification uses an unpinned verifier")
    if any(
        policy_ref not in context.dependency_lock.policies
        for policy_ref in verification.policy_refs
    ):
        raise InvariantViolation("verification uses an unpinned policy")

    understood_intents = tuple(intent.intent_id for intent in understanding.intents)
    verified_intents = tuple(result.intent_id for result in verification.intent_results)
    if len(understood_intents) != len(verified_intents) or set(
        understood_intents
    ) != set(verified_intents):
        raise ReferenceWorkflowError(
            "verification must decide every understood intent exactly once"
        )

    actual_by_ref = {item.to_ref(): item for item in evidence_items}
    verified_refs = tuple(
        evidence_ref
        for result in verification.intent_results
        for evidence_ref in result.evidence_refs
    )
    if (
        verification.evidence_bundle_fingerprint
        != fingerprint_artifact_refs(verified_refs)
    ):
        raise ReferenceWorkflowError(
            "verification Evidence bundle fingerprint is inconsistent"
        )
    if verification.aggregate_decision != aggregate_verification_decision(
        tuple(result.decision for result in verification.intent_results)
    ):
        raise ReferenceWorkflowError("aggregate verification decision is inconsistent")
    if len(verified_refs) != len(actual_by_ref) or set(verified_refs) != set(
        actual_by_ref
    ):
        raise ReferenceWorkflowError(
            "verification must consume exactly the supplied Evidence"
        )
    for result in verification.intent_results:
        if any(
            actual_by_ref[evidence_ref].intent_id != result.intent_id
            for evidence_ref in result.evidence_refs
        ):
            raise ReferenceWorkflowError(
                "verification Evidence belongs to another intent"
            )
