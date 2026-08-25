from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from threading import Lock
from typing import Annotated, Protocol

from pydantic import Field, model_validator

from intent_platform.application.action_pipeline import (
    ActionPipeline,
    ActionPipelinePreview,
    ActionPreviewDisposition,
)
from intent_platform.application.conversation_model_input import (
    ConversationHistoryMessage,
    ConversationMessageRole,
    ConversationTurnMessage,
    build_conversation_model_input,
)
from intent_platform.application.decision_time import (
    capture_post_runtime_decision_time,
)
from intent_platform.application.read_only_runtime import (
    ReadOnlyRuntimeCompleted,
    ReadOnlyRuntimeOutcome,
)
from intent_platform.application.turn_run_launcher import (
    DependencyLockFactory,
    ReadOnlyRuntimeFactory,
    RunLaunchDisposition,
    RunSubject,
    TurnRunLauncher,
    bind_prepared_model_input,
)
from intent_platform.domain.assembly import (
    ActiveRunFence,
    append_message,
    close_candidate_manually,
    snapshot_candidate,
    start_candidate,
)
from intent_platform.domain.base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    fingerprint_text,
)
from intent_platform.domain.context import MessageRecord, RunContext, TurnSnapshot
from intent_platform.domain.enums import MessageAssemblyDisposition, RunStatus
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.domain.state_machine import InvalidRunTransition, assert_run_transition

_LANGUAGE = re.compile(r"^[a-z]{2,3}(?:-[A-Z]{2})?$")


def _utc_now() -> datetime:
    return datetime.now(UTC)

# Backward-compatible simulator boundary names now point to the shared input contracts.
SimulationMessageRole = ConversationMessageRole
SimulationHistoryMessage = ConversationHistoryMessage
SimulationTurnMessage = ConversationTurnMessage


class SimulatorServiceError(RuntimeError):
    """Safe base error for the experimental simulator boundary."""


class SimulatorUnavailableError(SimulatorServiceError):
    pass


class SimulatorConflictError(SimulatorServiceError):
    pass


class SimulatorSubjectNotFound(SimulatorServiceError):
    pass


class SimulationClaimDisposition(StrEnum):
    CLAIMED = "claimed"
    EXACT_REPLAY = "exact_replay"


class SimulationRequest(ContractModel):
    simulation_id: OpaqueId
    conversation_key: OpaqueId
    history: Annotated[tuple[SimulationHistoryMessage, ...], Field(max_length=10)] = ()
    turn_messages: Annotated[
        tuple[SimulationTurnMessage, ...],
        Field(min_length=1, max_length=10),
    ]

    @model_validator(mode="after")
    def validate_bounded_messages(self) -> SimulationRequest:
        build_conversation_model_input(
            expected_response_language="en",
            history=self.history,
            current_user_turn=self.turn_messages,
        )
        return self


class SimulatorSubject(ContractModel):
    tenant_id: OpaqueId
    subject_id: OpaqueId
    revision: Annotated[int, Field(ge=0)]


class SimulatorIdentityPort(Protocol):
    def resolve_active(
        self,
        *,
        tenant_id: str,
        trusted_email: str,
    ) -> SimulatorSubject: ...


class RunBudgetInitializer(Protocol):
    def initialize_run(self, context: RunContext, created_at: datetime) -> None: ...


class RunBudgetFactory(Protocol):
    def for_tenant(self, tenant_id: str) -> RunBudgetInitializer: ...


class SimulatorActionPipelineFactory(Protocol):
    """Create the tenant-scoped product policy path used for a dry-run preview."""

    def for_tenant(self, tenant_id: str) -> ActionPipeline: ...


class SimulationRunClaimPort(Protocol):
    def claim(
        self,
        *,
        tenant_id: str,
        simulation_id: str,
        request_fingerprint: Fingerprint,
    ) -> SimulationClaimDisposition: ...


class InMemorySimulationRunClaims:
    """Atomic process-local claim ledger used by deterministic tests and local demos."""

    def __init__(self) -> None:
        self._claims: dict[tuple[str, str], Fingerprint] = {}
        self._lock = Lock()

    def claim(
        self,
        *,
        tenant_id: str,
        simulation_id: str,
        request_fingerprint: Fingerprint,
    ) -> SimulationClaimDisposition:
        key = (tenant_id, simulation_id)
        with self._lock:
            existing = self._claims.get(key)
            if existing is None:
                self._claims[key] = request_fingerprint
                return SimulationClaimDisposition.CLAIMED
            if existing != request_fingerprint:
                raise SimulatorConflictError(
                    "simulation id was already used for another request"
                )
            return SimulationClaimDisposition.EXACT_REPLAY


class SealedSimulationRevisions:
    """A simulated conversation exists only for its sealed turns, so its revision is local."""

    def __init__(self) -> None:
        self._revisions: dict[tuple[str, str], int] = {}
        self._lock = Lock()

    def pin(self, snapshot: TurnSnapshot) -> None:
        key = (snapshot.tenant_id, snapshot.conversation_id)
        with self._lock:
            self._revisions[key] = max(
                self._revisions.get(key, 0),
                snapshot.conversation_revision,
            )

    def current_conversation_revision(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> int:
        with self._lock:
            revision = self._revisions.get((tenant_id, conversation_id))
        if revision is None:
            raise SimulatorUnavailableError("simulated conversation revision is unknown")
        return revision


class SimulatorRun(ContractModel):
    simulation_id: OpaqueId
    context: RunContext
    runtime: ReadOnlyRuntimeOutcome
    action_preview: ActionPipelinePreview | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> SimulatorRun:
        if (
            self.runtime.tenant_id != self.context.tenant_id
            or self.runtime.run_id != self.context.run_id
            or self.runtime.scenario_ref != self.context.scenario_ref
        ):
            raise ValueError("simulator runtime outcome crossed the pinned context")
        if self.action_preview is not None and (
            self.action_preview.tenant_id != self.context.tenant_id
            or self.action_preview.run_id != self.context.run_id
        ):
            raise ValueError("simulator action preview crossed the pinned context")
        if self.action_preview is not None and not isinstance(
            self.runtime, ReadOnlyRuntimeCompleted
        ):
            raise ValueError("a failed-closed simulation cannot carry an action preview")
        return self


class SimulatorServicePort(Protocol):
    def simulate(
        self,
        request: SimulationRequest,
        *,
        tenant_id: str,
        trusted_email: str,
        source_language: str,
        observed_at: datetime,
    ) -> SimulatorRun: ...


class ReadOnlySimulatorService:
    """Build an isolated run context and execute the read-only core synchronously."""

    def __init__(
        self,
        *,
        identity: SimulatorIdentityPort,
        budgets: RunBudgetFactory,
        claims: SimulationRunClaimPort,
        runtimes: ReadOnlyRuntimeFactory,
        dependency_lock_factory: DependencyLockFactory,
        action_pipelines: SimulatorActionPipelineFactory | None = None,
        clock: Callable[[], datetime] = _utc_now,
        deadline: timedelta = timedelta(seconds=60),
    ) -> None:
        if deadline <= timedelta(0) or deadline > timedelta(minutes=5):
            raise ValueError("simulator deadline must be in (0, 5 minutes]")
        self._identity = identity
        self._budgets = budgets
        self._claims = claims
        self._action_pipelines = action_pipelines
        self._clock = clock
        self._revisions = SealedSimulationRevisions()
        self._launcher = TurnRunLauncher(
            runtimes=runtimes,
            dependency_lock_factory=dependency_lock_factory,
            revisions=self._revisions,
            deadline=deadline,
        )

    def simulate(
        self,
        request: SimulationRequest,
        *,
        tenant_id: str,
        trusted_email: str,
        source_language: str,
        observed_at: datetime,
    ) -> SimulatorRun:
        try:
            return self._simulate(
                request,
                tenant_id=tenant_id,
                trusted_email=trusted_email,
                source_language=source_language,
                observed_at=observed_at,
            )
        except SimulatorServiceError:
            raise
        except Exception:
            raise SimulatorServiceError("simulation failed safely") from None

    def _simulate(
        self,
        request: SimulationRequest,
        *,
        tenant_id: str,
        trusted_email: str,
        source_language: str,
        observed_at: datetime,
    ) -> SimulatorRun:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise SimulatorServiceError("simulator clock must be timezone-aware")
        if _LANGUAGE.fullmatch(source_language) is None:
            raise SimulatorServiceError("simulator source language is invalid")
        observed_at = observed_at.astimezone(UTC)
        subject = self._identity.resolve_active(
            tenant_id=tenant_id,
            trusted_email=trusted_email,
        )
        if subject.tenant_id != tenant_id:
            raise SimulatorServiceError("simulator identity crossed tenant scope")

        response_language = source_language
        model_input = build_conversation_model_input(
            expected_response_language=response_language,
            history=request.history,
            current_user_turn=request.turn_messages,
        ).canonical_json()
        conversation_id = (
            "sim-conversation-"
            f"{fingerprint_text(chr(31).join((tenant_id, request.conversation_key)))[:32]}"
        )
        turn_id = (
            "sim-turn-"
            f"{fingerprint_text(chr(31).join((tenant_id, request.simulation_id)))[:32]}"
        )
        snapshot = _seal_simulated_turn(
            request,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            turn_id=turn_id,
            observed_at=observed_at,
        )
        self._revisions.pin(snapshot)
        prepared = self._launcher.prepare(
            snapshot,
            subject=RunSubject(
                tenant_id=subject.tenant_id,
                subject_id=subject.subject_id,
                revision=subject.revision,
            ),
            observed_at=observed_at,
        )
        prepared = bind_prepared_model_input(
            prepared,
            model_input=model_input,
            mode="contextual",
        )
        budget = self._budgets.for_tenant(tenant_id)
        try:
            budget.initialize_run(prepared.context, observed_at)
        except SimulatorConflictError:
            raise
        except SimulatorUnavailableError:
            raise
        except Exception as exc:
            raise SimulatorUnavailableError(
                "simulator run budget is unavailable"
            ) from exc
        request_fingerprint = fingerprint_text(
            chr(31).join(
                (
                    tenant_id,
                    subject.subject_id,
                    response_language,
                    request.canonical_fingerprint(),
                )
            )
        )
        disposition = self._claims.claim(
            tenant_id=tenant_id,
            simulation_id=request.simulation_id,
            request_fingerprint=request_fingerprint,
        )
        if disposition == SimulationClaimDisposition.EXACT_REPLAY:
            raise SimulatorConflictError(
                "simulation replay requires a new simulation id"
            )
        launch = self._launcher.launch(
            prepared,
            model_input=model_input,
            language=response_language,
        )
        if launch.disposition == RunLaunchDisposition.SUPERSEDED or launch.runtime is None:
            raise SimulatorConflictError(
                "simulation was superseded by a newer conversation revision"
            )
        action_preview = None
        if isinstance(launch.runtime, ReadOnlyRuntimeCompleted):
            decision_at, decision_failure = capture_post_runtime_decision_time(
                prepared.context,
                launch.runtime,
                tick_at=observed_at,
                clock=self._clock,
            )
            action_preview = (
                ActionPipelinePreview(
                    disposition=ActionPreviewDisposition.NO_ACTION,
                    reason_code=decision_failure,
                    tenant_id=prepared.context.tenant_id,
                    run_id=prepared.context.run_id,
                    run_fence=_advance_to_verified(prepared.fence),
                )
                if decision_failure is not None
                else self._preview_action(
                    prepared.context,
                    prepared.fence,
                    launch.runtime,
                    tenant_id=tenant_id,
                    now=decision_at,
                )
            )
        return SimulatorRun(
            simulation_id=request.simulation_id,
            context=prepared.context,
            runtime=launch.runtime,
            action_preview=action_preview,
        )

    def _preview_action(
        self,
        context: RunContext,
        created_fence: ActiveRunFence,
        runtime: ReadOnlyRuntimeCompleted,
        *,
        tenant_id: str,
        now: datetime,
    ) -> ActionPipelinePreview | None:
        if self._action_pipelines is None:
            return None
        pipeline = self._action_pipelines.for_tenant(tenant_id)
        evidence = (
            runtime.read_execution.evidence_items
            if runtime.read_execution is not None
            else ()
        )
        return pipeline.preview(
            context,
            runtime.outcome.verification,
            evidence,
            understanding=runtime.understanding.result,
            active_run=_advance_to_verified(created_fence),
            now=now,
        )


def _seal_simulated_turn(
    request: SimulationRequest,
    *,
    tenant_id: str,
    conversation_id: str,
    turn_id: str,
    observed_at: datetime,
) -> TurnSnapshot:
    """Seal the simulated turn through the real assembly domain, not a constant."""

    limits = ExecutionLimits()
    offset = len(request.history)
    candidate = None
    for index, message in enumerate(request.turn_messages):
        record = MessageRecord(
            tenant_id=tenant_id,
            message_id=message.message_id,
            conversation_id=conversation_id,
            source_event_id="sim-event-"
            + fingerprint_text(
                chr(31).join((request.simulation_id, message.message_id))
            )[:32],
            sequence=offset + index + 1,
            text=message.text,
            received_at=observed_at,
        )
        if candidate is None:
            result = start_candidate(
                record,
                turn_id=turn_id,
                observed_at=observed_at,
                limits=limits,
            )
        else:
            result = append_message(candidate, record, observed_at=observed_at)
        if (
            result.disposition != MessageAssemblyDisposition.ACCEPTED
            or result.candidate is None
        ):
            raise SimulatorServiceError(
                "simulation turn exceeds a pinned assembly limit"
            )
        candidate = result.candidate
    if candidate is None:
        raise SimulatorServiceError("simulation turn carries no messages")
    return snapshot_candidate(
        close_candidate_manually(candidate, observed_at=observed_at)
    )


def _advance_to_verified(created: ActiveRunFence) -> ActiveRunFence:
    """Replay the same read-only states Live reaches before policy evaluation."""

    current = created
    for target in (
        RunStatus.INFERRED,
        RunStatus.RETRIEVING,
        RunStatus.EVIDENCE_READY,
        RunStatus.VERIFIED,
    ):
        try:
            assert_run_transition(current.status, target)
        except InvalidRunTransition as exc:
            raise SimulatorServiceError(str(exc)) from exc
        current = current.model_copy(
            update={"status": target, "run_revision": current.run_revision + 1}
        )
    return current
