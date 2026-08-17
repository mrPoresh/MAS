from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, ClassVar

from pydantic import Field, TypeAdapter, model_validator

from .base import ContractModel, OpaqueId, ReasonCode, UtcDateTime
from .context import MessageRecord, TurnSnapshot
from .enums import (
    ClarificationOutcome,
    LateFragmentDisposition,
    MessageAssemblyDisposition,
    RunContinuationDisposition,
    RunStatus,
    TurnAssemblyStatus,
    TurnCloseReason,
)
from .limits import ExecutionLimits
from .state_machine import TERMINAL_STATUSES

_UTC_DATETIME_ADAPTER = TypeAdapter(UtcDateTime)


class AssemblyInvariantViolation(ValueError):
    """An input cannot be applied without violating a persisted assembly fence."""


class AssemblyScopeViolation(AssemblyInvariantViolation):
    pass


class AssemblyRevisionConflict(AssemblyInvariantViolation):
    pass


class DuplicateMessageConflict(AssemblyInvariantViolation):
    pass


class AssemblyClockRegression(AssemblyInvariantViolation):
    pass


class CandidateNotClosed(AssemblyInvariantViolation):
    pass


class LateFragmentViolation(AssemblyInvariantViolation):
    pass


def _assembled_text(messages: tuple[MessageRecord, ...]) -> str:
    return "\n".join(message.text for message in messages)


class TurnCandidate(ContractModel):
    """Durable, restart-safe state for one candidate user turn."""

    tenant_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    assembly_revision: Annotated[int, Field(ge=1)]
    conversation_revision: Annotated[int, Field(ge=1)]
    high_watermark: Annotated[int, Field(ge=1)]
    status: TurnAssemblyStatus
    limits: ExecutionLimits
    messages: Annotated[tuple[MessageRecord, ...], Field(min_length=1, max_length=10)]
    character_count: Annotated[int, Field(ge=1, le=12_000)]
    first_message_at: UtcDateTime
    last_message_at: UtcDateTime
    quiet_due_at: UtcDateTime
    hard_due_at: UtcDateTime
    closed_at: UtcDateTime | None = None
    close_reason: TurnCloseReason | None = None
    boundary_message_id: OpaqueId | None = None

    @property
    def text(self) -> str:
        return _assembled_text(self.messages)

    @model_validator(mode="after")
    def validate_candidate(self) -> TurnCandidate:
        if any(
            message.tenant_id != self.tenant_id
            or message.conversation_id != self.conversation_id
            for message in self.messages
        ):
            raise ValueError("candidate messages must match tenant and conversation scope")

        message_ids = tuple(message.message_id for message in self.messages)
        source_event_ids = tuple(message.source_event_id for message in self.messages)
        sequences = tuple(message.sequence for message in self.messages)
        if len(message_ids) != len(set(message_ids)):
            raise ValueError("candidate cannot repeat message ids")
        if len(source_event_ids) != len(set(source_event_ids)):
            raise ValueError("candidate cannot repeat source event ids")
        if tuple(sorted(sequences)) != sequences or len(sequences) != len(set(sequences)):
            raise ValueError("candidate messages must have strictly increasing sequences")
        if any(
            right != left + 1
            for left, right in zip(sequences, sequences[1:], strict=False)
        ):
            raise ValueError("candidate message sequences must be contiguous")
        received_times = tuple(message.received_at for message in self.messages)
        if tuple(sorted(received_times)) != received_times:
            raise ValueError("candidate message receipt times cannot move backwards")
        if self.high_watermark != sequences[-1]:
            raise ValueError("candidate high watermark must equal its final message sequence")
        if self.conversation_revision != self.high_watermark:
            raise ValueError("candidate revision fence must equal its high watermark")

        expected_text = _assembled_text(self.messages)
        if self.character_count != len(expected_text):
            raise ValueError("candidate character count must include message separators")
        if len(self.messages) > self.limits.max_messages:
            raise ValueError("candidate exceeds its pinned message limit")
        if self.character_count > self.limits.max_characters:
            raise ValueError("candidate exceeds its pinned character limit")

        if (
            self.first_message_at != self.messages[0].received_at
            or self.last_message_at != self.messages[-1].received_at
        ):
            raise ValueError("candidate times must equal persisted message receipt times")
        if self.assembly_revision not in {
            len(self.messages),
            len(self.messages) + 1,
        }:
            raise ValueError("candidate assembly revision is inconsistent with its messages")
        expected_quiet_due = self.last_message_at + timedelta(
            seconds=self.limits.quiet_window_seconds
        )
        expected_hard_due = self.first_message_at + timedelta(
            seconds=self.limits.hard_window_seconds
        )
        if self.quiet_due_at != expected_quiet_due:
            raise ValueError("quiet deadline must be derived from the last accepted message")
        if self.hard_due_at != expected_hard_due:
            raise ValueError("hard deadline must be derived from the first accepted message")

        if self.status == TurnAssemblyStatus.OPEN:
            if (
                self.closed_at is not None
                or self.close_reason is not None
                or self.boundary_message_id is not None
            ):
                raise ValueError("open candidate cannot contain closure state")
            if len(self.messages) >= self.limits.max_messages:
                raise ValueError("candidate at its message limit must be closed")
            if self.character_count >= self.limits.max_characters:
                raise ValueError("candidate at its character limit must be closed")
            if self.assembly_revision != len(self.messages):
                raise ValueError("open candidate cannot contain a closure revision")
        else:
            if self.closed_at is None or self.close_reason is None:
                raise ValueError("closed candidate requires time and reason")
            if self.closed_at < self.last_message_at:
                raise ValueError("candidate cannot close before its final accepted message")
            if self.close_reason == TurnCloseReason.MESSAGE_LIMIT:
                if len(self.messages) != self.limits.max_messages:
                    raise ValueError("message-limit closure requires an exact message limit")
                if self.boundary_message_id != self.messages[-1].message_id:
                    raise ValueError("message-limit boundary must be the final accepted message")
                if self.closed_at != self.last_message_at:
                    raise ValueError("message-limit closure must use persisted receipt time")
            elif self.close_reason == TurnCloseReason.CHARACTER_LIMIT:
                if self.boundary_message_id is None:
                    raise ValueError("character-limit closure requires its triggering message")
                if (
                    self.character_count != self.limits.max_characters
                    and self.boundary_message_id
                    in {message.message_id for message in self.messages}
                ):
                    raise ValueError(
                        "accepted character-limit boundary requires an exact character limit"
                    )
                if self.boundary_message_id in {
                    message.message_id for message in self.messages
                } and (
                    self.boundary_message_id != self.messages[-1].message_id
                    or self.closed_at != self.last_message_at
                ):
                    raise ValueError(
                        "accepted character-limit closure must use its final receipt"
                    )
            elif self.close_reason == TurnCloseReason.QUIET_WINDOW:
                if self.closed_at != self.quiet_due_at:
                    raise ValueError("quiet closure must use the persisted quiet deadline")
            elif self.close_reason == TurnCloseReason.HARD_WINDOW:
                if self.closed_at != self.hard_due_at:
                    raise ValueError("hard closure must use the persisted hard deadline")
            elif self.close_reason == TurnCloseReason.MANUAL_SUBMIT:
                if self.closed_at >= min(self.quiet_due_at, self.hard_due_at):
                    raise ValueError("manual closure cannot mask an elapsed deadline")
            if self.close_reason not in {
                TurnCloseReason.MESSAGE_LIMIT,
                TurnCloseReason.CHARACTER_LIMIT,
            } and self.boundary_message_id is not None:
                raise ValueError("time/manual closure cannot contain a boundary message")
        return self


class MessageAssemblyResult(ContractModel):
    disposition: MessageAssemblyDisposition
    candidate: TurnCandidate | None
    unconsumed_message: MessageRecord | None = None

    @model_validator(mode="after")
    def validate_result(self) -> MessageAssemblyResult:
        if self.disposition == MessageAssemblyDisposition.REJECTED_OVERSIZE:
            if self.candidate is not None or self.unconsumed_message is None:
                raise ValueError("oversize result must retain only its unconsumed message")
        elif self.disposition == MessageAssemblyDisposition.ROLLOVER_REQUIRED:
            if (
                self.candidate is None
                or self.candidate.status != TurnAssemblyStatus.CLOSED
                or self.unconsumed_message is None
            ):
                raise ValueError("rollover requires a closed candidate and unconsumed message")
        elif self.candidate is None or self.unconsumed_message is not None:
            raise ValueError("accepted/duplicate result requires one consumed candidate")
        return self


def start_candidate(
    message: MessageRecord,
    *,
    turn_id: OpaqueId,
    observed_at: datetime,
    limits: ExecutionLimits | None = None,
) -> MessageAssemblyResult:
    """Start a candidate from one message; all time and identity inputs are injected."""

    observed_at = _validate_observed_at(observed_at)
    if observed_at < message.received_at:
        raise AssemblyClockRegression("processing time cannot precede message receipt")
    pinned_limits = limits if limits is not None else ExecutionLimits()
    if len(message.text) > pinned_limits.max_characters:
        return MessageAssemblyResult(
            disposition=MessageAssemblyDisposition.REJECTED_OVERSIZE,
            candidate=None,
            unconsumed_message=message,
        )

    status = TurnAssemblyStatus.OPEN
    close_reason: TurnCloseReason | None = None
    boundary_message_id: OpaqueId | None = None
    closed_at: datetime | None = None
    if len(message.text) == pinned_limits.max_characters:
        status = TurnAssemblyStatus.CLOSED
        close_reason = TurnCloseReason.CHARACTER_LIMIT
        boundary_message_id = message.message_id
        closed_at = message.received_at
    elif pinned_limits.max_messages == 1:
        status = TurnAssemblyStatus.CLOSED
        close_reason = TurnCloseReason.MESSAGE_LIMIT
        boundary_message_id = message.message_id
        closed_at = message.received_at

    candidate = TurnCandidate(
        tenant_id=message.tenant_id,
        conversation_id=message.conversation_id,
        turn_id=turn_id,
        assembly_revision=1,
        conversation_revision=message.sequence,
        high_watermark=message.sequence,
        status=status,
        limits=pinned_limits,
        messages=(message,),
        character_count=len(message.text),
        first_message_at=message.received_at,
        last_message_at=message.received_at,
        quiet_due_at=message.received_at
        + timedelta(seconds=pinned_limits.quiet_window_seconds),
        hard_due_at=message.received_at
        + timedelta(seconds=pinned_limits.hard_window_seconds),
        closed_at=closed_at,
        close_reason=close_reason,
        boundary_message_id=boundary_message_id,
    )
    return MessageAssemblyResult(
        disposition=MessageAssemblyDisposition.ACCEPTED,
        candidate=candidate,
    )


def append_message(
    candidate: TurnCandidate,
    message: MessageRecord,
    *,
    observed_at: datetime,
) -> MessageAssemblyResult:
    """Apply one durable input with duplicate, scope, revision, and deadline fences."""

    observed_at = _validate_observed_at(observed_at)
    if observed_at < message.received_at:
        raise AssemblyClockRegression("processing time cannot precede message receipt")
    _assert_message_scope(candidate, message)
    duplicate = _find_duplicate(candidate, message)
    if duplicate is not None:
        if duplicate != message:
            raise DuplicateMessageConflict(
                "message id or source event id was reused with different content"
            )
        return MessageAssemblyResult(
            disposition=MessageAssemblyDisposition.DUPLICATE,
            candidate=candidate,
        )

    if candidate.status == TurnAssemblyStatus.CLOSED:
        return MessageAssemblyResult(
            disposition=MessageAssemblyDisposition.ROLLOVER_REQUIRED,
            candidate=candidate,
            unconsumed_message=message,
        )

    due = _close_if_due(candidate, message.received_at)
    if due != candidate:
        return MessageAssemblyResult(
            disposition=MessageAssemblyDisposition.ROLLOVER_REQUIRED,
            candidate=due,
            unconsumed_message=message,
        )
    if message.received_at < candidate.last_message_at:
        raise AssemblyClockRegression("message receipt time cannot move backwards")

    expected_sequence = candidate.high_watermark + 1
    if message.sequence != expected_sequence:
        raise AssemblyRevisionConflict(
            f"expected conversation revision {expected_sequence}, got {message.sequence}"
        )

    proposed_messages = candidate.messages + (message,)
    proposed_character_count = len(_assembled_text(proposed_messages))
    if proposed_character_count > candidate.limits.max_characters:
        closed = _close_candidate(
            candidate,
            closed_at=message.received_at,
            reason=TurnCloseReason.CHARACTER_LIMIT,
            boundary_message_id=message.message_id,
        )
        return MessageAssemblyResult(
            disposition=MessageAssemblyDisposition.ROLLOVER_REQUIRED,
            candidate=closed,
            unconsumed_message=message,
        )

    close_reason: TurnCloseReason | None = None
    closed_at: datetime | None = None
    boundary_message_id: OpaqueId | None = None
    if proposed_character_count == candidate.limits.max_characters:
        close_reason = TurnCloseReason.CHARACTER_LIMIT
        closed_at = message.received_at
        boundary_message_id = message.message_id
    elif len(proposed_messages) == candidate.limits.max_messages:
        close_reason = TurnCloseReason.MESSAGE_LIMIT
        closed_at = message.received_at
        boundary_message_id = message.message_id

    proposed_quiet_due = message.received_at + timedelta(
        seconds=candidate.limits.quiet_window_seconds
    )
    # Processing time must not close a candidate while durable events are still
    # being drained. The next message's receipt time is the boundary fence above;
    # once the backlog is empty, evaluate_candidate applies the elapsed deadline.

    accepted = TurnCandidate(
        tenant_id=candidate.tenant_id,
        conversation_id=candidate.conversation_id,
        turn_id=candidate.turn_id,
        assembly_revision=candidate.assembly_revision + 1,
        conversation_revision=message.sequence,
        high_watermark=message.sequence,
        status=(
            TurnAssemblyStatus.CLOSED
            if close_reason is not None
            else TurnAssemblyStatus.OPEN
        ),
        limits=candidate.limits,
        messages=proposed_messages,
        character_count=proposed_character_count,
        first_message_at=candidate.first_message_at,
        last_message_at=message.received_at,
        quiet_due_at=proposed_quiet_due,
        hard_due_at=candidate.hard_due_at,
        closed_at=closed_at,
        close_reason=close_reason,
        boundary_message_id=boundary_message_id,
    )
    return MessageAssemblyResult(
        disposition=MessageAssemblyDisposition.ACCEPTED,
        candidate=accepted,
    )


def evaluate_candidate(candidate: TurnCandidate, *, observed_at: datetime) -> TurnCandidate:
    """Close a due candidate from persisted deadlines; otherwise return it unchanged."""

    observed_at = _validate_observed_at(observed_at)
    if candidate.status == TurnAssemblyStatus.CLOSED:
        return candidate
    if observed_at < candidate.last_message_at:
        raise AssemblyClockRegression("observed time cannot move backwards")
    return _close_if_due(candidate, observed_at)


def close_candidate_manually(
    candidate: TurnCandidate, *, observed_at: datetime
) -> TurnCandidate:
    observed_at = _validate_observed_at(observed_at)
    if candidate.status == TurnAssemblyStatus.CLOSED:
        return candidate
    if observed_at < candidate.last_message_at:
        raise AssemblyClockRegression("observed time cannot move backwards")
    due = _close_if_due(candidate, observed_at)
    if due != candidate:
        return due
    return _close_candidate(
        candidate,
        closed_at=observed_at,
        reason=TurnCloseReason.MANUAL_SUBMIT,
    )


def snapshot_candidate(candidate: TurnCandidate) -> TurnSnapshot:
    if (
        candidate.status != TurnAssemblyStatus.CLOSED
        or candidate.closed_at is None
        or candidate.close_reason is None
    ):
        raise CandidateNotClosed("turn snapshot requires a closed candidate")
    return TurnSnapshot(
        tenant_id=candidate.tenant_id,
        conversation_id=candidate.conversation_id,
        turn_id=candidate.turn_id,
        conversation_revision=candidate.conversation_revision,
        high_watermark=candidate.high_watermark,
        message_ids=tuple(message.message_id for message in candidate.messages),
        text=candidate.text,
        closed_at=candidate.closed_at,
        close_reason=candidate.close_reason,
    )


def _assert_message_scope(candidate: TurnCandidate, message: MessageRecord) -> None:
    if message.tenant_id != candidate.tenant_id:
        raise AssemblyScopeViolation("message tenant does not match candidate tenant")
    if message.conversation_id != candidate.conversation_id:
        raise AssemblyScopeViolation(
            "message conversation does not match candidate conversation"
        )


def _find_duplicate(
    candidate: TurnCandidate, message: MessageRecord
) -> MessageRecord | None:
    for existing in candidate.messages:
        if (
            existing.message_id == message.message_id
            or existing.source_event_id == message.source_event_id
        ):
            return existing
    return None


def _close_if_due(candidate: TurnCandidate, observed_at: datetime) -> TurnCandidate:
    timed_closure = _due_closure(
        hard_due_at=candidate.hard_due_at,
        quiet_due_at=candidate.quiet_due_at,
        observed_at=observed_at,
    )
    if timed_closure is None:
        return candidate
    reason, closed_at = timed_closure
    return _close_candidate(
        candidate,
        closed_at=closed_at,
        reason=reason,
    )


def _due_closure(
    *,
    hard_due_at: datetime,
    quiet_due_at: datetime,
    observed_at: datetime,
) -> tuple[TurnCloseReason, datetime] | None:
    hard_due = observed_at >= hard_due_at
    quiet_due = observed_at >= quiet_due_at
    if not hard_due and not quiet_due:
        return None
    if hard_due and (not quiet_due or hard_due_at <= quiet_due_at):
        return TurnCloseReason.HARD_WINDOW, hard_due_at
    return TurnCloseReason.QUIET_WINDOW, quiet_due_at


def _close_candidate(
    candidate: TurnCandidate,
    *,
    closed_at: datetime,
    reason: TurnCloseReason,
    boundary_message_id: OpaqueId | None = None,
) -> TurnCandidate:
    payload = candidate.model_dump(mode="python")
    payload.update(
        {
            "assembly_revision": candidate.assembly_revision + 1,
            "status": TurnAssemblyStatus.CLOSED,
            "closed_at": closed_at,
            "close_reason": reason,
            "boundary_message_id": boundary_message_id,
        }
    )
    return TurnCandidate.model_validate(payload, strict=True)


def _validate_observed_at(observed_at: datetime) -> datetime:
    return _UTC_DATETIME_ADAPTER.validate_python(observed_at, strict=True)


class ActionCommitBoundary(ContractModel):
    """Explicit durable fence after which a late fragment cannot cancel an action run."""

    tenant_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    run_id: OpaqueId
    action_commit_id: OpaqueId
    command_id: OpaqueId
    run_revision: Annotated[int, Field(ge=1)]
    conversation_revision: Annotated[int, Field(ge=1)]
    turn_high_watermark: Annotated[int, Field(ge=1)]
    committed_at: UtcDateTime

    @model_validator(mode="after")
    def validate_commit_fence(self) -> ActionCommitBoundary:
        if self.turn_high_watermark != self.conversation_revision:
            raise ValueError("action commit must pin the exact turn revision")
        return self


class ActiveRunFence(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    run_id: OpaqueId
    run_revision: Annotated[int, Field(ge=0)]
    conversation_revision: Annotated[int, Field(ge=1)]
    turn_high_watermark: Annotated[int, Field(ge=1)]
    status: RunStatus
    action_commit: ActionCommitBoundary | None = None

    @model_validator(mode="after")
    def validate_active_fence(self) -> ActiveRunFence:
        if self.turn_high_watermark != self.conversation_revision:
            raise ValueError("active run must pin the exact turn revision")
        if self.status in TERMINAL_STATUSES and self.action_commit is None:
            raise ValueError("terminal run requires an action commit audit boundary")
        if self.status in {
            RunStatus.COMMAND_READY,
            RunStatus.EXECUTING,
            RunStatus.RECONCILING,
        } and self.action_commit is None:
            raise ValueError("command-ready run requires an explicit action commit boundary")
        if self.action_commit is not None:
            commit = self.action_commit
            if (
                commit.tenant_id != self.tenant_id
                or commit.conversation_id != self.conversation_id
                or commit.turn_id != self.turn_id
                or commit.run_id != self.run_id
            ):
                raise ValueError("action commit is outside the active run scope")
            if commit.turn_high_watermark != self.turn_high_watermark:
                raise ValueError("action commit does not match the active turn fence")
            if commit.run_revision > self.run_revision:
                raise ValueError("action commit revision cannot exceed active run revision")
        return self


class LateFragmentResolution(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    run_id: OpaqueId
    fragment_message_id: OpaqueId
    fragment_sequence: Annotated[int, Field(ge=1)]
    turn_high_watermark: Annotated[int, Field(ge=1)]
    disposition: LateFragmentDisposition
    reason_code: ReasonCode
    superseded_run_id: OpaqueId | None = None
    action_commit_id: OpaqueId | None = None

    @model_validator(mode="after")
    def validate_resolution(self) -> LateFragmentResolution:
        if self.fragment_sequence <= self.turn_high_watermark:
            raise ValueError("late fragment must be newer than the active turn watermark")
        if self.disposition == LateFragmentDisposition.SUPERSEDE_ACTIVE_RUN:
            if self.superseded_run_id != self.run_id or self.action_commit_id is not None:
                raise ValueError("supersede decision must identify only the active run")
        elif self.superseded_run_id is not None or self.action_commit_id is None:
            raise ValueError("audit-only decision requires an action commit id")
        return self


def resolve_late_fragment(
    active_run: ActiveRunFence, message: MessageRecord
) -> LateFragmentResolution:
    """Resolve a post-snapshot fragment solely from persisted, explicit fences."""

    if message.tenant_id != active_run.tenant_id:
        raise AssemblyScopeViolation("late fragment tenant does not match active run")
    if message.conversation_id != active_run.conversation_id:
        raise AssemblyScopeViolation("late fragment conversation does not match active run")
    if message.sequence <= active_run.turn_high_watermark:
        raise LateFragmentViolation("message is not newer than the active turn snapshot")

    if active_run.action_commit is None:
        return LateFragmentResolution(
            tenant_id=active_run.tenant_id,
            conversation_id=active_run.conversation_id,
            run_id=active_run.run_id,
            fragment_message_id=message.message_id,
            fragment_sequence=message.sequence,
            turn_high_watermark=active_run.turn_high_watermark,
            disposition=LateFragmentDisposition.SUPERSEDE_ACTIVE_RUN,
            reason_code="late_fragment_before_action_commit",
            superseded_run_id=active_run.run_id,
        )
    return LateFragmentResolution(
        tenant_id=active_run.tenant_id,
        conversation_id=active_run.conversation_id,
        run_id=active_run.run_id,
        fragment_message_id=message.message_id,
        fragment_sequence=message.sequence,
        turn_high_watermark=active_run.turn_high_watermark,
        disposition=LateFragmentDisposition.AUDIT_ONLY,
        reason_code="late_fragment_after_action_commit",
        action_commit_id=active_run.action_commit.action_commit_id,
    )


class RunContinuation(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    run_id: OpaqueId
    turn_high_watermark: Annotated[int, Field(ge=1)]
    observed_conversation_revision: Annotated[int, Field(ge=1)]
    disposition: RunContinuationDisposition
    reason_code: ReasonCode
    action_commit_id: OpaqueId | None = None

    @model_validator(mode="after")
    def validate_continuation(self) -> RunContinuation:
        moved = self.observed_conversation_revision > self.turn_high_watermark
        if self.disposition == RunContinuationDisposition.CONTINUE:
            if moved:
                raise ValueError("a moved conversation cannot continue its earlier run")
            if self.action_commit_id is not None:
                raise ValueError("an intact fence cannot carry an action commit id")
        elif not moved:
            raise ValueError("an intact revision fence cannot end its own run")
        elif (self.disposition == RunContinuationDisposition.AUDIT_ONLY) != (
            self.action_commit_id is not None
        ):
            raise ValueError("audit-only continuation requires an action commit id")
        return self


def resolve_run_continuation(
    active_run: ActiveRunFence,
    *,
    observed_conversation_revision: int,
) -> RunContinuation:
    """Decide an in-flight run's fate from the currently persisted conversation revision."""

    if isinstance(observed_conversation_revision, bool) or not isinstance(
        observed_conversation_revision, int
    ):
        raise TypeError("observed conversation revision must be an integer")
    if observed_conversation_revision < active_run.turn_high_watermark:
        raise AssemblyRevisionConflict(
            "conversation revision moved below the active turn watermark"
        )

    if observed_conversation_revision == active_run.turn_high_watermark:
        return RunContinuation(
            tenant_id=active_run.tenant_id,
            conversation_id=active_run.conversation_id,
            run_id=active_run.run_id,
            turn_high_watermark=active_run.turn_high_watermark,
            observed_conversation_revision=observed_conversation_revision,
            disposition=RunContinuationDisposition.CONTINUE,
            reason_code="revision_fence_intact",
        )
    if active_run.action_commit is None:
        return RunContinuation(
            tenant_id=active_run.tenant_id,
            conversation_id=active_run.conversation_id,
            run_id=active_run.run_id,
            turn_high_watermark=active_run.turn_high_watermark,
            observed_conversation_revision=observed_conversation_revision,
            disposition=RunContinuationDisposition.SUPERSEDE_ACTIVE_RUN,
            reason_code="late_fragment_before_action_commit",
        )
    return RunContinuation(
        tenant_id=active_run.tenant_id,
        conversation_id=active_run.conversation_id,
        run_id=active_run.run_id,
        turn_high_watermark=active_run.turn_high_watermark,
        observed_conversation_revision=observed_conversation_revision,
        disposition=RunContinuationDisposition.AUDIT_ONLY,
        reason_code="late_fragment_after_action_commit",
        action_commit_id=active_run.action_commit.action_commit_id,
    )


class ClarificationPolicyDecision(ContractModel):
    MAX_ATTEMPTS: ClassVar[int] = 3

    attempt_number: Annotated[int, Field(ge=1, le=MAX_ATTEMPTS)]
    outcome: ClarificationOutcome
    target_status: RunStatus
    reason_code: ReasonCode

    @model_validator(mode="after")
    def validate_policy_decision(self) -> ClarificationPolicyDecision:
        if self.attempt_number < self.MAX_ATTEMPTS:
            if (
                self.outcome != ClarificationOutcome.CLARIFY
                or self.target_status != RunStatus.NEEDS_CLARIFICATION
            ):
                raise ValueError("attempts one and two must request clarification")
        elif (
            self.outcome != ClarificationOutcome.HANDOFF
            or self.target_status != RunStatus.HANDOFF
        ):
            raise ValueError("the third failed attempt must hand off")
        return self


def next_clarification(attempts_so_far: int) -> ClarificationPolicyDecision:
    if isinstance(attempts_so_far, bool) or not isinstance(attempts_so_far, int):
        raise TypeError("clarification attempt count must be an integer")
    if attempts_so_far < 0 or attempts_so_far >= ClarificationPolicyDecision.MAX_ATTEMPTS:
        raise AssemblyRevisionConflict("clarification attempts must be between zero and two")
    attempt = attempts_so_far + 1
    if attempt < ClarificationPolicyDecision.MAX_ATTEMPTS:
        return ClarificationPolicyDecision(
            attempt_number=attempt,
            outcome=ClarificationOutcome.CLARIFY,
            target_status=RunStatus.NEEDS_CLARIFICATION,
            reason_code="clarification_required",
        )
    return ClarificationPolicyDecision(
        attempt_number=attempt,
        outcome=ClarificationOutcome.HANDOFF,
        target_status=RunStatus.HANDOFF,
        reason_code="clarification_attempts_exhausted",
    )
