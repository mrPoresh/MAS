from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import Field, StringConstraints, TypeAdapter, model_validator

from intent_platform.application.action_pipeline import (
    ActionPipeline,
    ActionPipelineDisposition,
    ActionPipelineOutcome,
)
from intent_platform.application.clarification_handoff import (
    build_clarification_handoff_material,
)
from intent_platform.application.conversation_model_input import (
    ConversationModelInput,
    ConversationModelInputError,
)
from intent_platform.application.decision_time import (
    capture_post_runtime_decision_time,
)
from intent_platform.application.read_only_runtime import (
    ReadOnlyRuntimeCompleted,
    ReadOnlyRuntimeError,
)
from intent_platform.application.reply_delivery import build_reply_plan
from intent_platform.application.run_audit import RunAudit, build_run_audit
from intent_platform.application.run_timing import RUN_COMMIT_LEASE_MARGIN
from intent_platform.application.turn_run_launcher import (
    RunLaunchDisposition,
    RunLaunchError,
    RunSubject,
    TurnRunLauncher,
    bind_prepared_model_input,
)
from intent_platform.application.verified_reply_delivery import (
    PreparedVerifiedResponseDelivery,
    prepare_verified_response_delivery,
)
from intent_platform.domain.assembly import (
    ActiveRunFence,
    ClarificationEpisodeState,
    ClarificationEpisodeTransition,
    commit_clarification_transition,
    commit_resolution_transition,
)
from intent_platform.domain.base import (
    ContractModel,
    OpaqueId,
    ReasonCode,
    UtcDateTime,
)
from intent_platform.domain.context import ModelInputMode, RunContext, TurnSnapshot
from intent_platform.domain.decisions import VerificationResult
from intent_platform.domain.delivery import ReplyPlan
from intent_platform.domain.enums import (
    ActionName,
    ClarificationEpisodeStatus,
    IntentId,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.execution import ActionCommand
from intent_platform.domain.state_machine import InvalidRunTransition, assert_run_transition
from intent_platform.observability import (
    TraceContext,
    activate_trace,
    get_flow_recorder,
    new_trace,
)

_OPAQUE_ID_ADAPTER = TypeAdapter(OpaqueId)
_UTC_DATETIME_ADAPTER = TypeAdapter(UtcDateTime)
Clock = Callable[[], datetime]
ConversationModelInputMode = ModelInputMode

# A sealed turn that has produced a verification has walked this far already;
# the launcher records the fence at CREATED, so the worker replays the states
# the read-only runtime actually passed through rather than inventing a jump.
_READ_ONLY_PROGRESSION = (
    RunStatus.INFERRED,
    RunStatus.RETRIEVING,
    RunStatus.EVIDENCE_READY,
    RunStatus.VERIFIED,
)


class RunLaunchRetryableError(RuntimeError):
    """Provider-neutral lease or write conflict which is safe to retry."""


class RunLaunchWorkerContractError(ValueError):
    """A repository result crossed a scope, lease, or snapshot contract."""


class SealedTurnView(Protocol):
    @property
    def tenant_id(self) -> str: ...

    @property
    def conversation_id(self) -> str: ...

    @property
    def turn_id(self) -> str: ...

    @property
    def snapshot(self) -> TurnSnapshot: ...

    @property
    def attempt_count(self) -> int: ...

    @property
    def available_at(self) -> datetime | None: ...

    @property
    def dead_lettered_at(self) -> datetime | None: ...

    @property
    def lease_owner(self) -> str | None: ...

    @property
    def lease_until(self) -> datetime | None: ...


LanguageCode = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")]


class RunConversation(ContractModel):
    """What the launcher needs to know about the conversation behind a turn.

    Language belongs here rather than on the subject because it is a property of
    the conversation, not of the person: the same subject may hold conversations
    in different languages, and it is the conversation that records which one was
    chosen.
    """

    subject: RunSubject
    language: LanguageCode
    clarification_episode: ClarificationEpisodeState


class RunBudgetOpener(Protocol):
    """Open the ledger that enforces the model-call ceiling for one run.

    The runtime reserves against this ledger and refuses to call a model when it
    does not exist, so opening it is part of launching a run rather than an
    optimisation. An adapter raises RunLaunchError when it cannot, which makes a
    storage failure a retry for this turn instead of a dead worker.
    """

    def initialize_run(self, context: RunContext, created_at: datetime) -> None: ...


class RunConversationLookup(Protocol):
    def conversation_for(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> RunConversation: ...


class ConversationModelInputSource(Protocol):
    """Load one snapshot-pinned, tenant-scoped understanding envelope."""

    def model_input_for(
        self,
        *,
        snapshot: TurnSnapshot,
        subject_id: str,
        expected_response_language: str,
    ) -> ConversationModelInput: ...


class SealedTurnRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def claim_sealed_turn(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> SealedTurnView | None: ...

    def record_run(
        self,
        *,
        turn_id: object,
        worker_id: object,
        context: RunContext,
        fence: ActiveRunFence,
        reason_code: str,
        command: ActionCommand | None,
        reply_plan: ReplyPlan | None,
        verified_delivery: PreparedVerifiedResponseDelivery | None = None,
        audit: RunAudit | None,
        clarification: ClarificationEpisodeTransition | None,
        now: datetime,
    ) -> SealedTurnView: ...

    def release_for_retry(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> SealedTurnView: ...

    def dead_letter(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> SealedTurnView: ...


class RunLaunchTickDisposition(StrEnum):
    IDLE = "idle"
    RUN_COMPLETED = "run_completed"
    RUN_SUPERSEDED = "run_superseded"
    RETRY_SCHEDULED = "retry_scheduled"
    DEAD_LETTERED = "dead_lettered"


class RunLaunchTickOutcome(ContractModel):
    disposition: RunLaunchTickDisposition
    tenant_id: OpaqueId
    conversation_id: OpaqueId | None = None
    turn_id: OpaqueId | None = None
    run_id: OpaqueId | None = None
    attempt_count: Annotated[int, Field(ge=0)] | None = None
    action: ActionPipelineDisposition | None = None
    reason_code: ReasonCode | None = None
    retry_at: UtcDateTime | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> RunLaunchTickOutcome:
        if self.disposition == RunLaunchTickDisposition.IDLE:
            if any(
                value is not None
                for value in (
                    self.conversation_id,
                    self.turn_id,
                    self.run_id,
                    self.attempt_count,
                    self.action,
                    self.reason_code,
                    self.retry_at,
                )
            ):
                raise ValueError("idle tick cannot identify work")
            return self
        if self.conversation_id is None or self.turn_id is None:
            raise ValueError("a claimed tick must identify its conversation and turn")
        if self.reason_code is None:
            raise ValueError("a claimed tick must record its reason")
        if self.disposition == RunLaunchTickDisposition.RETRY_SCHEDULED:
            if self.retry_at is None or self.action is not None:
                raise ValueError("a retry carries a retry time and no action disposition")
            return self
        if self.retry_at is not None:
            raise ValueError("only a retry carries a retry time")
        if self.disposition == RunLaunchTickDisposition.DEAD_LETTERED:
            if self.run_id is not None or self.action is not None:
                raise ValueError("a dead-lettered turn never launched a run")
            return self
        if self.run_id is None:
            raise ValueError("a launched run must identify itself")
        if self.disposition == RunLaunchTickDisposition.RUN_SUPERSEDED and self.action is not None:
            raise ValueError("a superseded run cannot report an action disposition")
        return self


class RunLaunchWorker:
    """One deterministic tick that turns a persisted sealed turn into a run.

    Assembly and run execution are separate ticks on purpose: a model call must
    never happen under an assembly lease. This worker claims a turn that has been
    sealed but never launched, resolves its subject, runs the read-only core, and
    then drives the action path. A superseded run stops before the action path
    entirely, so a late fragment can never produce an action or a reply.

    The reply language comes from the conversation, never from this process. One
    worker serves every tenant, and a deployment-wide language would answer every
    conversation in the same one - or refuse the ones that chose another.

    Retries are bounded. A turn the launcher cannot turn into a run - a poison
    snapshot, a subject that never resolves, a provider that keeps refusing -
    would otherwise be reclaimed forever, holding a worker slot and spending a
    model budget on every pass. After max_attempts claims the turn is dead
    lettered: it leaves the queue permanently, keeping the reason that put it
    there, and produces neither a run nor a reply.
    """

    def __init__(
        self,
        repository: SealedTurnRepository,
        *,
        launcher: TurnRunLauncher,
        conversations: RunConversationLookup,
        model_inputs: ConversationModelInputSource | None = None,
        model_input_mode: ConversationModelInputMode = "legacy",
        budgets: RunBudgetOpener,
        clock: Clock,
        pipeline: ActionPipeline | None = None,
        worker_id: str,
        lease_duration: timedelta = timedelta(seconds=60),
        base_retry_delay: timedelta = timedelta(seconds=5),
        max_retry_delay: timedelta = timedelta(seconds=300),
        max_attempts: int = 5,
    ) -> None:
        self._repository = repository
        self._launcher = launcher
        self._conversations = conversations
        if model_input_mode not in {"legacy", "shadow", "contextual"}:
            raise ValueError("model_input_mode is invalid")
        if model_input_mode != "legacy" and model_inputs is None:
            raise ValueError("contextual and shadow modes require a model input source")
        self._model_inputs = model_inputs
        self._model_input_mode = model_input_mode
        self._budgets = budgets
        self._clock = clock
        self._pipeline = pipeline
        self._tenant_id = _validate_opaque_id(repository.tenant_id, field_name="tenant_id")
        self._worker_id = _validate_opaque_id(worker_id, field_name="worker_id")
        self._lease_duration = _validate_duration(lease_duration, field_name="lease_duration")
        self._base_retry_delay = _validate_duration(
            base_retry_delay,
            field_name="base_retry_delay",
        )
        self._max_retry_delay = _validate_duration(
            max_retry_delay,
            field_name="max_retry_delay",
        )
        if self._max_retry_delay < self._base_retry_delay:
            raise ValueError("max_retry_delay cannot precede base_retry_delay")
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool):
            raise TypeError("max_attempts must be an integer")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least one")
        self._max_attempts = max_attempts

    def process_once(self, now: datetime) -> RunLaunchTickOutcome:
        observed_at = _validate_datetime(now, field_name="now")
        try:
            sealed = self._repository.claim_sealed_turn(
                worker_id=self._worker_id,
                now=observed_at,
                lease_until=observed_at + self._lease_duration,
            )
        except RunLaunchRetryableError:
            return self._idle()
        if sealed is None:
            return self._idle()
        _validate_sealed_turn(
            sealed,
            tenant_id=self._tenant_id,
            worker_id=self._worker_id,
            observed_at=observed_at,
        )
        persisted_trace = getattr(sealed, "trace_context", None)
        trace = persisted_trace if isinstance(persisted_trace, TraceContext) else new_trace()
        with activate_trace(trace.child()) as active:
            recorder = get_flow_recorder()
            if recorder is None:
                return self._launch(sealed, observed_at=observed_at)
            fields = {
                "tenant_id": self._tenant_id,
                "conversation_id": sealed.conversation_id,
                "turn_id": sealed.turn_id,
                "worker_id": self._worker_id,
                "attempt": sealed.attempt_count,
            }
            with recorder.stage(
                event="run.launch",
                stage="launch",
                trace=active,
                fields=fields,
            ):
                outcome = self._launch(sealed, observed_at=observed_at)
            recorder.emit(
                event="run.launch.outcome",
                stage="launch",
                status=outcome.disposition.value,
                reason_code=outcome.reason_code,
                trace=active,
                tenant_id=self._tenant_id,
                conversation_id=outcome.conversation_id,
                turn_id=outcome.turn_id,
                run_id=outcome.run_id,
                worker_id=self._worker_id,
                attempt=outcome.attempt_count,
            )
            return outcome

    def _launch(
        self,
        sealed: SealedTurnView,
        *,
        observed_at: datetime,
    ) -> RunLaunchTickOutcome:
        try:
            conversation = self._conversations.conversation_for(
                tenant_id=sealed.tenant_id,
                conversation_id=sealed.conversation_id,
            )
            prepared = self._launcher.prepare(
                sealed.snapshot,
                subject=conversation.subject,
                observed_at=observed_at,
            )
            model_input = self._model_input_for(sealed, conversation)
            prepared = bind_prepared_model_input(
                prepared,
                model_input=model_input,
                mode=self._model_input_mode,
            )
            # The runtime reserves every model call against this ledger and
            # refuses to call anything when it is missing, so it has to exist
            # before the run starts rather than after it asks.
            self._budgets.initialize_run(prepared.context, observed_at)
            launch = self._launcher.launch(
                prepared,
                model_input=model_input,
                # The language the conversation recorded, not one this process was
                # configured with: a single worker serves every tenant and every
                # conversation, and each of them may have chosen a different one.
                language=conversation.language,
            )
        except (RunLaunchError, ReadOnlyRuntimeError) as exc:
            return self._retry(sealed, observed_at=observed_at, reason=_reason_of(exc))

        if launch.disposition == RunLaunchDisposition.SUPERSEDED:
            return self._record(
                sealed,
                prepared.context,
                prepared.fence,
                disposition=RunLaunchTickDisposition.RUN_SUPERSEDED,
                reason=launch.reason_code,
                observed_at=observed_at,
                audit=build_run_audit(
                    context=prepared.context,
                    current_turn_input=sealed.snapshot.text,
                    reason_code=launch.reason_code,
                    runtime=None,
                ),
            )

        runtime = launch.runtime
        if not isinstance(runtime, ReadOnlyRuntimeCompleted):
            return self._record(
                sealed,
                prepared.context,
                prepared.fence,
                disposition=RunLaunchTickDisposition.RUN_COMPLETED,
                reason="read_only_runtime_failed_closed",
                observed_at=observed_at,
                audit=build_run_audit(
                    context=prepared.context,
                    current_turn_input=sealed.snapshot.text,
                    reason_code="read_only_runtime_failed_closed",
                    runtime=runtime,
                ),
            )

        verified = _advance(prepared.fence, *_READ_ONLY_PROGRESSION)
        verification = runtime.outcome.verification
        decision_at, decision_failure = self._decision_time(
            prepared.context,
            runtime,
            tick_at=observed_at,
        )
        lease_until = sealed.lease_until
        if lease_until is None:
            raise RunLaunchWorkerContractError("claimed turn lost its lease deadline")
        lease_until = _validate_datetime(lease_until, field_name="sealed.lease_until")
        if decision_failure is not None:
            if decision_at >= lease_until:
                return self._lease_race(sealed, retry_at=lease_until)
            failed_action = ActionPipelineOutcome(
                disposition=ActionPipelineDisposition.NO_ACTION,
                reason_code=decision_failure,
                tenant_id=prepared.context.tenant_id,
                run_id=prepared.context.run_id,
                run_fence=verified,
            )
            return self._record(
                sealed,
                prepared.context,
                verified,
                disposition=RunLaunchTickDisposition.RUN_COMPLETED,
                reason=decision_failure,
                observed_at=decision_at,
                action=failed_action.disposition,
                audit=build_run_audit(
                    context=prepared.context,
                    current_turn_input=sealed.snapshot.text,
                    reason_code=decision_failure,
                    runtime=runtime,
                    action=failed_action,
                ),
            )
        if decision_at + RUN_COMMIT_LEASE_MARGIN > lease_until:
            return self._lease_race(sealed, retry_at=lease_until)
        if not _turn_was_understood(verification):
            if (
                conversation.clarification_episode.status
                == ClarificationEpisodeStatus.HANDOFF_COMMITTED
            ):
                reason = "clarification_handoff_already_committed"
                return self._record(
                    sealed,
                    prepared.context,
                    _advance(verified, RunStatus.HANDOFF),
                    disposition=RunLaunchTickDisposition.RUN_COMPLETED,
                    reason=reason,
                    observed_at=decision_at,
                    audit=build_run_audit(
                        context=prepared.context,
                        current_turn_input=sealed.snapshot.text,
                        reason_code=reason,
                        runtime=runtime,
                    ),
                )
            clarification_decision, clarification = commit_clarification_transition(
                tenant_id=prepared.context.tenant_id,
                conversation_id=prepared.context.conversation_id,
                turn_id=prepared.context.turn_id,
                counted_revision=prepared.context.conversation_revision,
                current=conversation.clarification_episode,
                started_at=decision_at,
            )
            reason = clarification_decision.reason_code
            if (
                clarification_decision.target_status == RunStatus.HANDOFF
                and self._pipeline is not None
            ):
                material = build_clarification_handoff_material(
                    prepared.context,
                    clarification,
                    decision_at,
                )
                handoff_action = self._pipeline.run_clarification_handoff(
                    prepared.context,
                    material,
                    active_run=verified,
                    now=decision_at,
                )
                command = handoff_action.command
                if (
                    handoff_action.disposition != ActionPipelineDisposition.ENQUEUED
                    or command is None
                    or command.action != ActionName.MARK_OPERATOR_REQUIRED
                ):
                    return self._retry(
                        sealed,
                        observed_at=decision_at,
                        reason="clarification_handoff_action_unavailable",
                    )
                handoff_reply_plan = build_reply_plan(
                    prepared.context,
                    runtime.outcome.response,
                    command.action,
                    decision_at,
                )
                return self._record(
                    sealed,
                    prepared.context,
                    handoff_action.run_fence,
                    disposition=RunLaunchTickDisposition.RUN_COMPLETED,
                    reason=reason,
                    observed_at=decision_at,
                    clarification=clarification,
                    action=handoff_action.disposition,
                    command=command,
                    reply_plan=handoff_reply_plan,
                    audit=build_run_audit(
                        context=prepared.context,
                        current_turn_input=sealed.snapshot.text,
                        reason_code=reason,
                        runtime=runtime,
                        action=handoff_action,
                    ),
                )
            if clarification_decision.target_status == RunStatus.NEEDS_CLARIFICATION:
                try:
                    clarification_delivery = prepare_verified_response_delivery(
                        prepared.context,
                        verified,
                        verification,
                        runtime.outcome.response,
                        decision_at,
                    )
                except (TypeError, ValueError):
                    clarification_delivery = None
                if clarification_delivery is not None:
                    return self._record(
                        sealed,
                        prepared.context,
                        clarification_delivery.fence,
                        disposition=RunLaunchTickDisposition.RUN_COMPLETED,
                        reason=reason,
                        observed_at=decision_at,
                        clarification=clarification,
                        command=clarification_delivery.command,
                        reply_plan=clarification_delivery.reply_plan,
                        verified_delivery=clarification_delivery,
                        audit=build_run_audit(
                            context=prepared.context,
                            current_turn_input=sealed.snapshot.text,
                            reason_code=reason,
                            runtime=runtime,
                        ),
                    )
            return self._record(
                sealed,
                prepared.context,
                _advance(verified, clarification_decision.target_status),
                disposition=RunLaunchTickDisposition.RUN_COMPLETED,
                reason=reason,
                observed_at=decision_at,
                clarification=clarification,
                audit=build_run_audit(
                    context=prepared.context,
                    current_turn_input=sealed.snapshot.text,
                    reason_code=reason,
                    runtime=runtime,
                ),
            )

        clarification = commit_resolution_transition(
            tenant_id=prepared.context.tenant_id,
            conversation_id=prepared.context.conversation_id,
            turn_id=prepared.context.turn_id,
            counted_revision=prepared.context.conversation_revision,
            current=conversation.clarification_episode,
        )
        action: ActionPipelineOutcome | None = None
        if self._pipeline is not None:
            action = self._pipeline.run(
                prepared.context,
                verification,
                (
                    runtime.read_execution.evidence_items
                    if runtime.read_execution is not None
                    else ()
                ),
                understanding=runtime.understanding.result,
                active_run=verified,
                now=decision_at,
            )
        command = action.command if action is not None else None
        reply_plan: ReplyPlan | None = None
        if action is not None and action.disposition == ActionPipelineDisposition.ENQUEUED:
            if command is None or command.action == ActionName.STORE_REPLY:
                raise RunLaunchWorkerContractError(
                    "an enqueued parent action requires a business command"
                )
            reply_plan = build_reply_plan(
                prepared.context,
                runtime.outcome.response,
                command.action,
                decision_at,
            )
        verified_delivery: PreparedVerifiedResponseDelivery | None = None
        delivery_failure: ReasonCode | None = None
        if action is None or action.disposition != ActionPipelineDisposition.ENQUEUED:
            try:
                verified_delivery = prepare_verified_response_delivery(
                    prepared.context,
                    verified,
                    verification,
                    runtime.outcome.response,
                    decision_at,
                )
            except (TypeError, ValueError):
                # A partially pinned or contradictory delivery authority must
                # never turn composed text into an outbound message.
                delivery_failure = "verified_reply_delivery_rejected"
            if verified_delivery is not None:
                command = verified_delivery.command
                reply_plan = verified_delivery.reply_plan
        reason = action.reason_code if action is not None else "read_only_run_completed"
        if delivery_failure is not None:
            reason = delivery_failure
        return self._record(
            sealed,
            prepared.context,
            (
                verified_delivery.fence
                if verified_delivery is not None
                else (action.run_fence if action is not None else verified)
            ),
            disposition=RunLaunchTickDisposition.RUN_COMPLETED,
            reason=reason,
            observed_at=decision_at,
            clarification=clarification,
            action=action.disposition if action is not None else None,
            command=command,
            reply_plan=reply_plan,
            verified_delivery=verified_delivery,
            audit=build_run_audit(
                context=prepared.context,
                current_turn_input=sealed.snapshot.text,
                reason_code=reason,
                runtime=runtime,
                action=action,
            ),
        )

    def _model_input_for(
        self,
        sealed: SealedTurnView,
        conversation: RunConversation,
    ) -> str:
        """Choose exactly one canonical model input without an extra model call.

        ``shadow`` validates and measures the contextual envelope but keeps the
        sealed turn as the input to Understanding.  ``contextual`` fails
        closed when the snapshot-pinned source is unavailable; it never silently
        falls back to a context-free decision.
        """

        if self._model_input_mode == "legacy":
            self._emit_model_input(
                sealed,
                status="legacy",
                history_message_count=0,
                history_character_count=0,
                current_turn_message_count=len(sealed.snapshot.message_ids),
                current_turn_character_count=len(sealed.snapshot.text),
            )
            return sealed.snapshot.text

        source = self._model_inputs
        if source is None:  # Constructor validation keeps this unreachable.
            raise RunLaunchWorkerContractError("model input source disappeared")
        recorder = get_flow_recorder()
        source_fields = {
            "tenant_id": self._tenant_id,
            "conversation_id": sealed.conversation_id,
            "turn_id": sealed.turn_id,
            "model_input_mode": self._model_input_mode,
        }
        try:
            envelope = (
                recorder.observe(
                    event="model.input.context",
                    stage="launch",
                    operation=lambda: source.model_input_for(
                        snapshot=sealed.snapshot,
                        subject_id=conversation.subject.subject_id,
                        expected_response_language=conversation.language,
                    ),
                    fields=source_fields,
                )
                if recorder is not None
                else source.model_input_for(
                    snapshot=sealed.snapshot,
                    subject_id=conversation.subject.subject_id,
                    expected_response_language=conversation.language,
                )
            )
            if not isinstance(envelope, ConversationModelInput):
                raise ConversationModelInputError(
                    "model input source returned an invalid contract"
                )
            canonical = envelope.canonical_json()
        except ConversationModelInputError:
            self._emit_model_input(
                sealed,
                status="degraded",
                reason_code="conversation_context_unavailable",
                history_message_count=0,
                history_character_count=0,
                current_turn_message_count=len(sealed.snapshot.message_ids),
                current_turn_character_count=len(sealed.snapshot.text),
            )
            if self._model_input_mode == "shadow":
                return sealed.snapshot.text
            raise RunLaunchError("conversation model input is unavailable") from None

        self._emit_model_input(
            sealed,
            status=("selected" if self._model_input_mode == "contextual" else "shadowed"),
            history_message_count=len(envelope.history),
            history_character_count=sum(len(message.text) for message in envelope.history),
            current_turn_message_count=len(envelope.current_user_turn),
            current_turn_character_count=sum(
                len(message.text) for message in envelope.current_user_turn
            ),
        )
        return canonical if self._model_input_mode == "contextual" else sealed.snapshot.text

    def _emit_model_input(
        self,
        sealed: SealedTurnView,
        *,
        status: str,
        history_message_count: int,
        history_character_count: int,
        current_turn_message_count: int,
        current_turn_character_count: int,
        reason_code: str | None = None,
    ) -> None:
        recorder = get_flow_recorder()
        if recorder is None:
            return
        recorder.emit(
            event="model.input.selected",
            stage="launch",
            status=status,
            reason_code=reason_code,
            tenant_id=self._tenant_id,
            conversation_id=sealed.conversation_id,
            turn_id=sealed.turn_id,
            model_input_mode=self._model_input_mode,
            history_message_count=history_message_count,
            history_character_count=history_character_count,
            current_turn_message_count=current_turn_message_count,
            current_turn_character_count=current_turn_character_count,
            current_turn_sequence_from=(
                sealed.snapshot.high_watermark - len(sealed.snapshot.message_ids) + 1
            ),
            current_turn_sequence_to=sealed.snapshot.high_watermark,
        )

    def _decision_time(
        self,
        context: RunContext,
        runtime: ReadOnlyRuntimeCompleted,
        *,
        tick_at: datetime,
    ) -> tuple[datetime, ReasonCode | None]:
        return capture_post_runtime_decision_time(
            context,
            runtime,
            tick_at=tick_at,
            clock=self._clock,
        )

    def _record(
        self,
        sealed: SealedTurnView,
        context: RunContext,
        fence: ActiveRunFence,
        *,
        disposition: RunLaunchTickDisposition,
        reason: ReasonCode,
        observed_at: datetime,
        clarification: ClarificationEpisodeTransition | None = None,
        action: ActionPipelineDisposition | None = None,
        command: ActionCommand | None = None,
        reply_plan: ReplyPlan | None = None,
        verified_delivery: PreparedVerifiedResponseDelivery | None = None,
        audit: RunAudit | None = None,
    ) -> RunLaunchTickOutcome:
        prepared_business_action = action == ActionPipelineDisposition.ENQUEUED
        prepared_direct_delivery = verified_delivery is not None
        if prepared_business_action and prepared_direct_delivery:
            raise RunLaunchWorkerContractError(
                "one run cannot commit a business action and direct StoreReply"
            )
        prepared_command = prepared_business_action or prepared_direct_delivery
        if prepared_command != (command is not None) or prepared_command != (
            reply_plan is not None
        ):
            raise RunLaunchWorkerContractError(
                "only one authorized delivery or business action may commit a command"
            )
        if verified_delivery is not None and (
            command != verified_delivery.command
            or reply_plan != verified_delivery.reply_plan
            or fence != verified_delivery.fence
        ):
            raise RunLaunchWorkerContractError(
                "direct StoreReply contradicts its verified delivery bundle"
            )
        try:
            record_kwargs: dict[str, object] = {
                "turn_id": sealed.turn_id,
                "worker_id": self._worker_id,
                "context": context,
                "fence": fence,
                "reason_code": reason,
                "command": command,
                "reply_plan": reply_plan,
                "audit": audit,
                "clarification": clarification,
                "now": observed_at,
            }
            if verified_delivery is not None:
                record_kwargs["verified_delivery"] = verified_delivery
            self._repository.record_run(**record_kwargs)  # type: ignore[arg-type]
        except RunLaunchRetryableError:
            return self._retry(sealed, observed_at=observed_at, reason="run_write_conflict")
        return RunLaunchTickOutcome(
            disposition=disposition,
            tenant_id=self._tenant_id,
            conversation_id=sealed.conversation_id,
            turn_id=sealed.turn_id,
            run_id=context.run_id,
            attempt_count=sealed.attempt_count,
            action=action,
            reason_code=reason,
        )

    def _retry(
        self,
        sealed: SealedTurnView,
        *,
        observed_at: datetime,
        reason: ReasonCode,
    ) -> RunLaunchTickOutcome:
        # attempt_count is incremented by the claim itself, so it counts how many
        # times this turn has been picked up, whatever went wrong afterwards. That
        # is the right measure for a poison turn: the cause varies, the outcome -
        # a turn that never becomes a run - does not.
        if sealed.attempt_count >= self._max_attempts:
            return self._dead_letter(
                sealed,
                observed_at=observed_at,
                reason="launch_budget_exhausted",
            )
        available_at = observed_at + self._backoff(sealed.attempt_count)
        try:
            released = self._repository.release_for_retry(
                turn_id=sealed.turn_id,
                worker_id=self._worker_id,
                now=observed_at,
                available_at=available_at,
                reason_code=reason,
            )
            retry_at = released.available_at
            retry_reason = reason
        except RunLaunchRetryableError:
            if sealed.lease_until is None:
                raise RunLaunchWorkerContractError(
                    "claimed turn lost its lease deadline"
                ) from None
            retry_at = sealed.lease_until
            retry_reason = "lease_race"
        return RunLaunchTickOutcome(
            disposition=RunLaunchTickDisposition.RETRY_SCHEDULED,
            tenant_id=self._tenant_id,
            conversation_id=sealed.conversation_id,
            turn_id=sealed.turn_id,
            attempt_count=sealed.attempt_count,
            retry_at=retry_at,
            reason_code=retry_reason,
        )

    def _lease_race(
        self,
        sealed: SealedTurnView,
        *,
        retry_at: datetime,
    ) -> RunLaunchTickOutcome:
        """Yield a retry without writing through a lease that is no longer safe.

        Runtime calls are blocking. Production composition keeps their deadline
        inside the claim lease, but this final fence prevents a delayed or
        misconfigured runtime from preparing a command or pretending it could
        still commit atomically.
        """

        return RunLaunchTickOutcome(
            disposition=RunLaunchTickDisposition.RETRY_SCHEDULED,
            tenant_id=self._tenant_id,
            conversation_id=sealed.conversation_id,
            turn_id=sealed.turn_id,
            attempt_count=sealed.attempt_count,
            retry_at=retry_at,
            reason_code="lease_race",
        )

    def _dead_letter(
        self,
        sealed: SealedTurnView,
        *,
        observed_at: datetime,
        reason: ReasonCode,
    ) -> RunLaunchTickOutcome:
        try:
            dead = self._repository.dead_letter(
                turn_id=sealed.turn_id,
                worker_id=self._worker_id,
                now=observed_at,
                reason_code=reason,
            )
        except RunLaunchRetryableError:
            raise RunLaunchWorkerContractError("dead letter lost its lease") from None
        if dead.dead_lettered_at is None:
            raise RunLaunchWorkerContractError("dead-lettered turn did not leave the queue")
        return RunLaunchTickOutcome(
            disposition=RunLaunchTickDisposition.DEAD_LETTERED,
            tenant_id=self._tenant_id,
            conversation_id=sealed.conversation_id,
            turn_id=sealed.turn_id,
            attempt_count=sealed.attempt_count,
            reason_code=reason,
        )

    def _backoff(self, attempt_count: int) -> timedelta:
        exponent = max(attempt_count - 1, 0)
        scaled: timedelta = self._base_retry_delay * (2**exponent)
        return scaled if scaled < self._max_retry_delay else self._max_retry_delay

    def _idle(self) -> RunLaunchTickOutcome:
        return RunLaunchTickOutcome(
            disposition=RunLaunchTickDisposition.IDLE,
            tenant_id=self._tenant_id,
        )


def _advance(fence: ActiveRunFence, *targets: RunStatus) -> ActiveRunFence:
    current = fence
    for target in targets:
        try:
            assert_run_transition(current.status, target)
        except InvalidRunTransition as exc:
            raise RunLaunchWorkerContractError(str(exc)) from exc
        current = current.model_copy(
            update={"status": target, "run_revision": current.run_revision + 1}
        )
    return current


def _turn_was_understood(verification: VerificationResult) -> bool:
    """Whether this turn resolved into something the system could answer.

    Resolved is not the same as favourable. A blocked bonus and a handoff are
    both answers: the system knew what was asked and said so, and section 49
    ends the episode on either. Only a turn that produced nothing but a request
    to rephrase, or nothing but the unknown intent, is unresolved.
    """

    if verification.aggregate_decision == VerificationDecision.NEEDS_CLARIFICATION:
        return False
    return any(result.intent_id != IntentId.UNKNOWN for result in verification.intent_results)


def _reason_of(exc: Exception) -> ReasonCode:
    if isinstance(exc, ReadOnlyRuntimeError):
        return "read_only_runtime_error"
    return "run_launch_error"


def _validate_sealed_turn(
    sealed: SealedTurnView,
    *,
    tenant_id: str,
    worker_id: str,
    observed_at: datetime,
) -> None:
    if sealed.tenant_id != tenant_id or sealed.snapshot.tenant_id != tenant_id:
        raise RunLaunchWorkerContractError("claimed turn crossed tenant scope")
    if sealed.snapshot.conversation_id != sealed.conversation_id:
        raise RunLaunchWorkerContractError("claimed turn envelope contradicts its snapshot")
    if sealed.snapshot.turn_id != sealed.turn_id:
        raise RunLaunchWorkerContractError("claimed turn envelope contradicts its turn id")
    if sealed.attempt_count < 1:
        raise RunLaunchWorkerContractError("claimed turn did not record its attempt")
    if sealed.dead_lettered_at is not None:
        raise RunLaunchWorkerContractError("claimed turn was already dead lettered")
    if sealed.available_at is not None:
        # A turn sealed before any launcher existed carries no dispatch state at
        # all, so an absent availability means "due now", not "never due".
        available_at = _validate_datetime(
            sealed.available_at,
            field_name="sealed.available_at",
        )
        if available_at > observed_at:
            raise RunLaunchWorkerContractError("claimed turn is not due")
    if sealed.lease_owner != worker_id or sealed.lease_until is None:
        raise RunLaunchWorkerContractError("claimed turn is not leased by this worker")
    lease_until = _validate_datetime(sealed.lease_until, field_name="sealed.lease_until")
    if lease_until <= observed_at:
        raise RunLaunchWorkerContractError("claimed turn lease is already expired")


def _validate_opaque_id(value: object, *, field_name: str) -> str:
    try:
        return _OPAQUE_ID_ADAPTER.validate_python(value, strict=True)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a strict opaque id") from exc


def _validate_datetime(value: object, *, field_name: str) -> datetime:
    try:
        return _UTC_DATETIME_ADAPTER.validate_python(value, strict=True)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a timezone-aware datetime") from exc


def _validate_duration(value: object, *, field_name: str) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise ValueError(f"{field_name} must be a positive timedelta")
    return value
