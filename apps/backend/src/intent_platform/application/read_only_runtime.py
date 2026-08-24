from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal

from pydantic import model_validator

from intent_platform.application.read_executor import ReadExecutionOutcome, ReadExecutor
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import (
    PlannedReadBatch,
    ReadPlanner,
    ScenarioResolver,
)
from intent_platform.application.understanding_runtime import (
    UnderstandingFailedClosed,
    UnderstandingRuntime,
    UnderstandingSucceeded,
)
from intent_platform.domain.base import ContractModel, OpaqueId, VersionedRef
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import EvidenceRevisionScope, SemanticStatus
from intent_platform.domain.inference import IntentHypothesis
from intent_platform.domain.read_outcomes import (
    AuthoritativeRevision,
    AuthoritativeVersionMap,
    EvidenceReadOutcome,
    ReadOnlyRunOutcome,
)
from intent_platform.observability import current_trace, get_flow_recorder, new_trace

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ReadOnlyRuntimeError(RuntimeError):
    """Pinned read-only orchestration failed before it could return a safe outcome."""


class ReadOnlyRuntimeCompleted(ContractModel):
    status: Literal["completed"] = "completed"
    tenant_id: OpaqueId
    run_id: OpaqueId
    scenario_ref: VersionedRef
    understanding: UnderstandingSucceeded
    read_batch: PlannedReadBatch | None = None
    read_execution: ReadExecutionOutcome | None = None
    outcome: ReadOnlyRunOutcome

    @model_validator(mode="after")
    def validate_scope_and_read_pair(self) -> ReadOnlyRuntimeCompleted:
        if (self.read_batch is None) != (self.read_execution is None):
            raise ValueError("read batch and execution must be present together")
        scope = (self.tenant_id, self.run_id)
        if (
            self.understanding.result.meta.tenant_id,
            self.understanding.result.meta.run_id,
        ) != scope:
            raise ValueError("understanding is outside runtime scope")
        if (
            self.outcome.response.meta.tenant_id,
            self.outcome.response.meta.run_id,
        ) != scope:
            raise ValueError("read-only outcome is outside runtime scope")
        return self


class ReadOnlyRuntimeFailedClosed(ContractModel):
    status: Literal["failed_closed"] = "failed_closed"
    tenant_id: OpaqueId
    run_id: OpaqueId
    scenario_ref: VersionedRef
    understanding: UnderstandingFailedClosed


type ReadOnlyRuntimeOutcome = ReadOnlyRuntimeCompleted | ReadOnlyRuntimeFailedClosed


class ReadOnlyIntentRuntime:
    """Provider-neutral understand -> resolve -> read -> verify runtime."""

    def __init__(
        self,
        *,
        understanding: UnderstandingRuntime,
        resolver: ScenarioResolver,
        planner: ReadPlanner,
        executor: ReadExecutor,
        verifier: DeterministicReadOnlyVerifier,
        clock: Clock = _utc_now,
        expected_language: str | None = None,
    ) -> None:
        self._understanding = understanding
        self._resolver = resolver
        self._planner = planner
        self._executor = executor
        self._verifier = verifier
        self._clock = clock
        self._expected_language = expected_language

    def run(self, context: RunContext, text: str) -> ReadOnlyRuntimeOutcome:
        recorder = get_flow_recorder()
        if recorder is None:
            return self._run(context, text)
        trace = current_trace() or new_trace()
        fingerprint = context.dependency_lock.canonical_fingerprint()
        with recorder.stage(
            event="runtime.read_only",
            stage="intent_runtime",
            trace=trace,
            fields={
                "tenant_id": context.tenant_id,
                "conversation_id": context.conversation_id,
                "turn_id": context.turn_id,
                "run_id": context.run_id,
                "dependency_fingerprint": fingerprint,
            },
        ):
            outcome = self._run(context, text)
        understanding = outcome.understanding
        execution = (
            outcome.read_execution
            if isinstance(outcome, ReadOnlyRuntimeCompleted)
            else None
        )
        recorder.emit(
            event="runtime.read_only.outcome",
            stage="intent_runtime",
            status=outcome.status,
            trace=trace,
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id,
            run_id=context.run_id,
            dependency_fingerprint=fingerprint,
            model_call_count=len(understanding.attempts),
            intent_count=(
                len(understanding.result.intents)
                if isinstance(understanding, UnderstandingSucceeded)
                else 0
            ),
            read_call_count=len(execution.results) if execution is not None else 0,
            parallel_read_count=(
                execution.reservation.parallel_reads_observed
                if execution is not None
                else 0
            ),
            input_tokens=understanding.usage.input_tokens,
            output_tokens=understanding.usage.output_tokens,
            cached_input_tokens=understanding.usage.cached_input_tokens,
            cost_microunits=understanding.usage.cost_microunits,
        )
        return outcome

    def _run(self, context: RunContext, text: str) -> ReadOnlyRuntimeOutcome:
        started_at = self._clock()
        _require_time(started_at)
        if not text.strip():
            raise ReadOnlyRuntimeError("read-only runtime requires non-blank input")
        _remaining_seconds(context, started_at)

        recorder = get_flow_recorder()
        trace = current_trace() or new_trace()
        common = {
            "tenant_id": context.tenant_id,
            "conversation_id": context.conversation_id,
            "turn_id": context.turn_id,
            "run_id": context.run_id,
            "dependency_fingerprint": context.dependency_lock.canonical_fingerprint(),
        }
        understanding = (
            recorder.observe(
                event="runtime.understand",
                stage="understand",
                operation=lambda: self._understanding.understand(context, text),
                trace=trace,
                fields=common,
            )
            if recorder is not None
            else self._understanding.understand(context, text)
        )
        if isinstance(understanding, UnderstandingFailedClosed):
            return ReadOnlyRuntimeFailedClosed(
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                scenario_ref=context.scenario_ref,
                understanding=understanding,
            )

        result = understanding.result
        _remaining_seconds(context, self._clock())
        if self._expected_language is not None and _language_base(
            result.language
        ) != _language_base(self._expected_language):
            raise ReadOnlyRuntimeError(
                "understanding language differs from the trusted source language"
            )
        scenario = None
        if result.intents:
            scenario = (
                recorder.observe(
                    event="runtime.scenario_resolve",
                    stage="scenario_resolve",
                    operation=lambda: self._resolver.resolve(context, result),
                    trace=trace,
                    fields=common,
                )
                if recorder is not None
                else self._resolver.resolve(context, result)
            )

        read_batch: PlannedReadBatch | None = None
        read_execution: ReadExecutionOutcome | None = None
        read_outcomes: tuple[EvidenceReadOutcome, ...] = ()
        if scenario is not None and _may_read(result.semantic_status, result.intents):
            understood_intents = {intent.intent_id for intent in result.intents}
            if any(
                binding.intent_id in understood_intents
                for binding in scenario.read_bindings
            ):
                planned_at = self._clock()
                _remaining_seconds(context, planned_at)
                read_batch = (
                    recorder.observe(
                        event="runtime.read_plan",
                        stage="read_plan",
                        operation=lambda: self._planner.plan(
                            context,
                            result,
                            scenario,
                            created_at=planned_at,
                        ),
                        trace=trace,
                        fields=common,
                    )
                    if recorder is not None
                    else self._planner.plan(
                        context,
                        result,
                        scenario,
                        created_at=planned_at,
                    )
                )
                timeout_seconds = _remaining_seconds(context, self._clock())
                read_execution = (
                    recorder.observe(
                        event="runtime.read_execute",
                        stage="read_execute",
                        operation=lambda: self._executor.execute(
                            context,
                            read_batch,
                            timeout_seconds=timeout_seconds,
                        ),
                        trace=trace,
                        fields={
                            **common,
                            "read_call_count": len(read_batch.plan.calls),
                            "parallel_read_count": read_batch.plan.max_parallelism,
                        },
                    )
                    if recorder is not None
                    else self._executor.execute(
                        context,
                        read_batch,
                        timeout_seconds=timeout_seconds,
                    )
                )
                read_outcomes = tuple(
                    outcome
                    for outcome in read_execution.read_outcomes
                    if outcome is not None
                )

        versions = _merge_versions(context, read_execution)
        verified_at = self._clock()
        _remaining_seconds(context, verified_at)
        outcome = (
            recorder.observe(
                event="runtime.verify",
                stage="verify",
                operation=lambda: self._verifier.verify(
                    context,
                    result,
                    read_outcomes,
                    versions,
                    now=verified_at,
                ),
                trace=trace,
                fields={
                    **common,
                    "evidence_refs": tuple(
                        evidence.meta.artifact_id
                        for read_outcome in read_outcomes
                        for evidence in read_outcome.items
                    ),
                },
            )
            if recorder is not None
            else self._verifier.verify(
                context,
                result,
                read_outcomes,
                versions,
                now=verified_at,
            )
        )
        if recorder is not None:
            verification = outcome.verification
            recorder.emit(
                event="runtime.verify.outcome",
                stage="verify",
                status="completed",
                trace=trace,
                tenant_id=context.tenant_id,
                conversation_id=context.conversation_id,
                turn_id=context.turn_id,
                run_id=context.run_id,
                verification_ref=verification.meta.artifact_id,
                verdict_refs=tuple(
                    item.meta.artifact_id for item in verification.intent_results
                ),
                evidence_refs=tuple(
                    ref.artifact_id
                    for item in verification.intent_results
                    for ref in item.evidence_refs
                ),
                policy_refs=tuple(
                    _telemetry_versioned_ref(ref) for ref in verification.policy_refs
                ),
                verification_decision=verification.aggregate_decision.value,
                response_refs=(outcome.response.meta.artifact_id,),
                dependency_fingerprint=context.dependency_lock.canonical_fingerprint(),
            )
        _remaining_seconds(context, self._clock())
        return ReadOnlyRuntimeCompleted(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            scenario_ref=context.scenario_ref,
            understanding=understanding,
            read_batch=read_batch,
            read_execution=read_execution,
            outcome=outcome,
        )


def _may_read(
    semantic_status: SemanticStatus,
    intents: tuple[IntentHypothesis, ...],
) -> bool:
    if semantic_status != SemanticStatus.COMPLETE:
        return False
    return all(not intent.missing_fields for intent in intents)


def _remaining_seconds(context: RunContext, observed_at: datetime) -> float:
    _require_time(observed_at)
    remaining = (context.deadline_at - observed_at.astimezone(UTC)).total_seconds()
    if remaining <= 0:
        raise ReadOnlyRuntimeError("read-only runtime deadline has expired")
    return remaining


def _language_base(language: str) -> str:
    return language.split("-", 1)[0]


def _telemetry_versioned_ref(ref: VersionedRef) -> str:
    return f"{ref.kind}.{ref.fingerprint}"


def _merge_versions(
    context: RunContext,
    execution: ReadExecutionOutcome | None,
) -> AuthoritativeVersionMap:
    ordered = [
        AuthoritativeRevision(
            revision_scope=EvidenceRevisionScope.SUBJECT,
            resource_id=context.subject_id,
            source_revision=context.subject_revision,
        ),
        AuthoritativeRevision(
            revision_scope=EvidenceRevisionScope.CONVERSATION,
            resource_id=context.conversation_id,
            source_revision=context.conversation_revision,
        ),
    ]
    if execution is not None:
        ordered.extend(execution.authoritative_revisions)
    unique: dict[tuple[EvidenceRevisionScope, str], AuthoritativeRevision] = {}
    for revision in ordered:
        key = (revision.revision_scope, revision.resource_id)
        existing = unique.get(key)
        if existing is not None and existing.source_revision != revision.source_revision:
            raise ReadOnlyRuntimeError("authoritative revision assertions conflict")
        unique.setdefault(key, revision)
    return AuthoritativeVersionMap(
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        revisions=tuple(unique.values()),
    )


def _require_time(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ReadOnlyRuntimeError("read-only runtime clock must be timezone-aware")
