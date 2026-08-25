from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import Field, model_validator

from intent_platform.application.read_only_runtime import (
    ReadOnlyIntentRuntime,
    ReadOnlyRuntimeCompleted,
    ReadOnlyRuntimeOutcome,
)
from intent_platform.domain.assembly import ActiveRunFence, resolve_run_continuation
from intent_platform.domain.base import (
    ContractModel,
    OpaqueId,
    ReasonCode,
    fingerprint_text,
)
from intent_platform.domain.context import (
    DependencyLock,
    ModelInputMode,
    RunContext,
    TurnSnapshot,
)
from intent_platform.domain.enums import RunContinuationDisposition, RunStatus
from intent_platform.domain.read_outcomes import CombinedReadOnlyResponse


class RunLaunchError(RuntimeError):
    """A sealed turn could not become a run without crossing a persisted fence."""


class RunSubject(ContractModel):
    tenant_id: OpaqueId
    subject_id: OpaqueId
    revision: Annotated[int, Field(ge=0)]


class ConversationRevisionPort(Protocol):
    def current_conversation_revision(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> int: ...


class ReadOnlyRuntimeFactory(Protocol):
    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime: ...


class DependencyLockFactory(Protocol):
    def __call__(self, *, tenant_id: str) -> DependencyLock: ...


class PreparedRun(ContractModel):
    """A run context and its revision fence, both derived from one sealed turn."""

    context: RunContext
    fence: ActiveRunFence

    @model_validator(mode="after")
    def validate_prepared_scope(self) -> PreparedRun:
        if (
            self.fence.tenant_id != self.context.tenant_id
            or self.fence.conversation_id != self.context.conversation_id
            or self.fence.turn_id != self.context.turn_id
            or self.fence.run_id != self.context.run_id
        ):
            raise ValueError("run fence is outside its own run context")
        if self.fence.conversation_revision != self.context.conversation_revision:
            raise ValueError("run fence and run context pin different revisions")
        return self


def bind_prepared_model_input(
    prepared: PreparedRun,
    *,
    model_input: str,
    mode: ModelInputMode,
) -> PreparedRun:
    """Bind the exact Understanding input before any durable run write.

    The initial prepared context intentionally has no input binding because the
    live context source is snapshot-dependent and can fail closed. Once bound,
    the same prepared run cannot be reused with another mode or input.
    """

    fingerprint = fingerprint_text(model_input)
    context = prepared.context
    if context.model_input_mode is not None or context.model_input_fingerprint is not None:
        if (
            context.model_input_mode != mode
            or context.model_input_fingerprint != fingerprint
        ):
            raise RunLaunchError("prepared run is already bound to another model input")
        return prepared
    payload = context.model_dump(mode="python")
    payload.update(
        {
            "model_input_mode": mode,
            "model_input_fingerprint": fingerprint,
        }
    )
    bound_context = RunContext.model_validate(payload, strict=True)
    return PreparedRun(context=bound_context, fence=prepared.fence)


class RunLaunchDisposition(StrEnum):
    COMPLETED = "completed"
    SUPERSEDED = "superseded"


class TurnRunLaunch(ContractModel):
    disposition: RunLaunchDisposition
    reason_code: ReasonCode
    prepared: PreparedRun
    runtime: ReadOnlyRuntimeOutcome | None = None
    reply: CombinedReadOnlyResponse | None = None

    @model_validator(mode="after")
    def validate_launch(self) -> TurnRunLaunch:
        if self.disposition == RunLaunchDisposition.SUPERSEDED:
            if self.reply is not None:
                raise ValueError("a superseded run cannot produce a reply")
            return self
        if self.runtime is None:
            raise ValueError("a completed launch requires a runtime outcome")
        expected = (
            self.runtime.outcome.response
            if isinstance(self.runtime, ReadOnlyRuntimeCompleted)
            else None
        )
        if self.reply != expected:
            raise ValueError("a completed launch must reply with its own runtime response")
        return self


class TurnRunLauncher:
    """Turn a persisted TurnSnapshot into a revision-fenced read-only run."""

    def __init__(
        self,
        *,
        runtimes: ReadOnlyRuntimeFactory,
        dependency_lock_factory: DependencyLockFactory,
        revisions: ConversationRevisionPort,
        deadline: timedelta = timedelta(seconds=60),
    ) -> None:
        if deadline <= timedelta(0) or deadline > timedelta(minutes=5):
            raise ValueError("run deadline must be in (0, 5 minutes]")
        self._runtimes = runtimes
        self._dependency_lock_factory = dependency_lock_factory
        self._revisions = revisions
        self._deadline = deadline

    def prepare(
        self,
        snapshot: TurnSnapshot,
        *,
        subject: RunSubject,
        observed_at: datetime,
    ) -> PreparedRun:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise RunLaunchError("run launcher clock must be timezone-aware")
        if subject.tenant_id != snapshot.tenant_id:
            raise RunLaunchError("run subject crossed the sealed turn tenant")
        if snapshot.high_watermark != snapshot.conversation_revision:
            raise RunLaunchError("sealed turn does not pin an exact conversation revision")
        observed_at = observed_at.astimezone(UTC)
        lock = self._dependency_lock_factory(tenant_id=snapshot.tenant_id)
        run_id = "run-" + fingerprint_text(
            chr(31).join((snapshot.tenant_id, snapshot.turn_id))
        )[:32]
        context = RunContext(
            tenant_id=snapshot.tenant_id,
            subject_id=subject.subject_id,
            conversation_id=snapshot.conversation_id,
            turn_id=snapshot.turn_id,
            turn_fingerprint=snapshot.canonical_fingerprint(),
            run_id=run_id,
            conversation_revision=snapshot.conversation_revision,
            subject_revision=subject.revision,
            scenario_ref=lock.scenario,
            dependency_lock=lock,
            deadline_at=observed_at + self._deadline,
        )
        fence = ActiveRunFence(
            tenant_id=snapshot.tenant_id,
            conversation_id=snapshot.conversation_id,
            turn_id=snapshot.turn_id,
            run_id=run_id,
            run_revision=0,
            conversation_revision=snapshot.conversation_revision,
            turn_high_watermark=snapshot.high_watermark,
            status=RunStatus.CREATED,
        )
        return PreparedRun(context=context, fence=fence)

    def launch(
        self,
        prepared: PreparedRun,
        *,
        model_input: str,
        language: str,
    ) -> TurnRunLaunch:
        if (
            prepared.context.model_input_mode is None
            or prepared.context.model_input_fingerprint != fingerprint_text(model_input)
        ):
            raise RunLaunchError("run context is not bound to the exact model input")
        superseded = self._superseded(prepared)
        if superseded is not None:
            return TurnRunLaunch(
                disposition=RunLaunchDisposition.SUPERSEDED,
                reason_code=superseded,
                prepared=prepared,
            )

        runtime = self._runtimes.create(
            tenant_id=prepared.context.tenant_id,
            language=language,
        )
        outcome = runtime.run(prepared.context, model_input)

        superseded = self._superseded(prepared)
        if superseded is not None:
            return TurnRunLaunch(
                disposition=RunLaunchDisposition.SUPERSEDED,
                reason_code=superseded,
                prepared=prepared,
                runtime=outcome,
            )
        return TurnRunLaunch(
            disposition=RunLaunchDisposition.COMPLETED,
            reason_code="revision_fence_intact",
            prepared=prepared,
            runtime=outcome,
            reply=(
                outcome.outcome.response
                if isinstance(outcome, ReadOnlyRuntimeCompleted)
                else None
            ),
        )

    def _superseded(self, prepared: PreparedRun) -> ReasonCode | None:
        observed = self._revisions.current_conversation_revision(
            tenant_id=prepared.context.tenant_id,
            conversation_id=prepared.context.conversation_id,
        )
        continuation = resolve_run_continuation(
            prepared.fence,
            observed_conversation_revision=observed,
        )
        if continuation.disposition == RunContinuationDisposition.CONTINUE:
            return None
        return continuation.reason_code
