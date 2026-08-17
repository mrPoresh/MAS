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
        started_at = self._clock()
        _require_time(started_at)
        if not text.strip():
            raise ReadOnlyRuntimeError("read-only runtime requires non-blank input")
        _remaining_seconds(context, started_at)

        understanding = self._understanding.understand(context, text)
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
            scenario = self._resolver.resolve(context, result)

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
                read_batch = self._planner.plan(
                    context,
                    result,
                    scenario,
                    created_at=planned_at,
                )
                read_execution = self._executor.execute(
                    context,
                    read_batch,
                    timeout_seconds=_remaining_seconds(context, self._clock()),
                )
                read_outcomes = tuple(
                    outcome
                    for outcome in read_execution.read_outcomes
                    if outcome is not None
                )

        versions = _merge_versions(context, read_execution)
        verified_at = self._clock()
        _remaining_seconds(context, verified_at)
        outcome = self._verifier.verify(
            context,
            result,
            read_outcomes,
            versions,
            now=verified_at,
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
