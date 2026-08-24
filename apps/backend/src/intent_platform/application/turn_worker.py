from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from pydantic import TypeAdapter, model_validator

from intent_platform.domain.assembly import (
    TurnCandidate,
    evaluate_candidate,
    snapshot_candidate,
)
from intent_platform.domain.base import ContractModel, OpaqueId, ReasonCode, UtcDateTime
from intent_platform.domain.context import TurnSnapshot
from intent_platform.domain.enums import TurnAssemblyStatus
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.observability import (
    TraceContext,
    activate_trace,
    get_flow_recorder,
    new_trace,
)

_OPAQUE_ID_ADAPTER = TypeAdapter(OpaqueId)
_UTC_DATETIME_ADAPTER = TypeAdapter(UtcDateTime)


class TurnAssemblyRetryableError(RuntimeError):
    """Provider-neutral concurrency/lease failure which is safe to retry."""


class TurnWorkerContractError(ValueError):
    """A repository result crossed a scope, lease, or candidate contract."""


class AssemblyEventView(Protocol):
    @property
    def tenant_id(self) -> str: ...

    @property
    def event_id(self) -> str: ...

    @property
    def conversation_id(self) -> str: ...

    @property
    def due_at(self) -> datetime: ...

    @property
    def lease_owner(self) -> str | None: ...

    @property
    def lease_until(self) -> datetime | None: ...


class TurnCandidateView(Protocol):
    @property
    def tenant_id(self) -> str: ...

    @property
    def conversation_id(self) -> str: ...

    @property
    def turn_id(self) -> str: ...

    @property
    def candidate(self) -> TurnCandidate: ...

    @property
    def next_due_at(self) -> datetime: ...

    @property
    def available_at(self) -> datetime: ...

    @property
    def lease_owner(self) -> str | None: ...

    @property
    def lease_until(self) -> datetime | None: ...


class TurnAssemblyRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def claim_due_event(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> AssemblyEventView | None: ...

    def apply_leased_event(
        self,
        *,
        event_id: object,
        worker_id: object,
        observed_at: datetime,
        limits: ExecutionLimits | None = None,
    ) -> TurnCandidateView: ...

    def release_event(
        self,
        *,
        event_id: object,
        worker_id: object,
        now: datetime,
        due_at: datetime,
    ) -> AssemblyEventView: ...

    def claim_due_candidate(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> TurnCandidateView | None: ...

    def complete_with_turn(
        self,
        *,
        worker_id: object,
        candidate: TurnCandidate,
        snapshot: TurnSnapshot,
        completed_at: datetime,
    ) -> TurnCandidateView: ...

    def release_candidate_lease(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        due_at: datetime,
    ) -> TurnCandidateView: ...


class TurnAssemblyTickDisposition(StrEnum):
    IDLE = "idle"
    EVENT_APPLIED = "event_applied"
    TURN_COMPLETED = "turn_completed"
    RETRY_SCHEDULED = "retry_scheduled"


class TurnAssemblyRetryTarget(StrEnum):
    POLL = "poll"
    EVENT = "event"
    CANDIDATE = "candidate"


class TurnAssemblyTickOutcome(ContractModel):
    disposition: TurnAssemblyTickDisposition
    tenant_id: OpaqueId
    conversation_id: OpaqueId | None = None
    event_id: OpaqueId | None = None
    turn_id: OpaqueId | None = None
    retry_target: TurnAssemblyRetryTarget | None = None
    retry_at: UtcDateTime | None = None
    reason_code: ReasonCode | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> TurnAssemblyTickOutcome:
        retry_values = (self.retry_target, self.retry_at, self.reason_code)
        has_any_retry = any(value is not None for value in retry_values)
        has_retry = all(value is not None for value in retry_values)
        if self.disposition == TurnAssemblyTickDisposition.IDLE:
            if any(
                value is not None
                for value in (
                    self.conversation_id,
                    self.event_id,
                    self.turn_id,
                    self.retry_target,
                    self.retry_at,
                    self.reason_code,
                )
            ):
                raise ValueError("idle tick cannot identify work or a retry")
        elif self.disposition == TurnAssemblyTickDisposition.EVENT_APPLIED:
            if (
                self.conversation_id is None
                or self.event_id is None
                or self.turn_id is None
                or has_any_retry
            ):
                raise ValueError("event-applied tick requires event, conversation, and turn")
        elif self.disposition == TurnAssemblyTickDisposition.TURN_COMPLETED:
            if (
                self.conversation_id is None
                or self.turn_id is None
                or self.event_id is not None
                or has_any_retry
            ):
                raise ValueError("turn-completed tick requires only conversation and turn")
        else:
            if not has_retry:
                raise ValueError("retry tick requires target, time, and reason")
            if self.retry_target == TurnAssemblyRetryTarget.POLL:
                if any(
                    value is not None
                    for value in (self.conversation_id, self.event_id, self.turn_id)
                ):
                    raise ValueError("poll retry cannot identify claimed work")
            elif self.retry_target == TurnAssemblyRetryTarget.EVENT:
                if (
                    self.conversation_id is None
                    or self.event_id is None
                    or self.turn_id is not None
                ):
                    raise ValueError("event retry requires conversation and event")
            elif (
                self.conversation_id is None
                or self.turn_id is None
                or self.event_id is not None
            ):
                raise ValueError("candidate retry requires conversation and turn")
        return self


class TurnAssemblyWorker:
    """One deterministic worker tick; process supervision owns the outer loop."""

    def __init__(
        self,
        repository: TurnAssemblyRepository,
        *,
        worker_id: str,
        lease_duration: timedelta = timedelta(seconds=30),
        retry_delay: timedelta = timedelta(seconds=1),
        limits: ExecutionLimits | None = None,
    ) -> None:
        self._repository = repository
        self._tenant_id = _validate_opaque_id(repository.tenant_id, field_name="tenant_id")
        self._worker_id = _validate_opaque_id(worker_id, field_name="worker_id")
        self._lease_duration = _validate_duration(
            lease_duration,
            field_name="lease_duration",
        )
        self._retry_delay = _validate_duration(retry_delay, field_name="retry_delay")
        self._limits = limits if limits is not None else ExecutionLimits()
        if not isinstance(self._limits, ExecutionLimits):
            raise TypeError("limits must be a strict ExecutionLimits")

    def process_once(self, now: datetime) -> TurnAssemblyTickOutcome:
        observed_at = _validate_datetime(now, field_name="now")
        lease_until = observed_at + self._lease_duration
        try:
            event = self._repository.claim_due_event(
                worker_id=self._worker_id,
                now=observed_at,
                lease_until=lease_until,
            )
        except TurnAssemblyRetryableError:
            return self._poll_retry(
                retry_at=observed_at + self._retry_delay,
                reason="event_claim_conflict",
            )

        if event is not None:
            persisted_trace = getattr(event, "trace_context", None)
            trace = (
                persisted_trace
                if isinstance(persisted_trace, TraceContext)
                else new_trace()
            )
            with activate_trace(trace.child()) as active:
                recorder = get_flow_recorder()
                if recorder is None:
                    return self._process_event(event, observed_at=observed_at)
                fields = {
                    "tenant_id": self._tenant_id,
                    "conversation_id": event.conversation_id,
                    "worker_id": self._worker_id,
                    "attempt": getattr(event, "attempt_count", None),
                }
                with recorder.stage(
                    event="assembly.event",
                    stage="assemble",
                    trace=active,
                    fields=fields,
                ):
                    outcome = self._process_event(event, observed_at=observed_at)
                recorder.emit(
                    event="assembly.event.outcome",
                    stage="assemble",
                    status=outcome.disposition.value,
                    trace=active,
                    tenant_id=self._tenant_id,
                    conversation_id=outcome.conversation_id,
                    turn_id=outcome.turn_id,
                    worker_id=self._worker_id,
                )
                return outcome

        try:
            record = self._repository.claim_due_candidate(
                worker_id=self._worker_id,
                now=observed_at,
                lease_until=lease_until,
            )
        except TurnAssemblyRetryableError:
            return self._poll_retry(
                retry_at=observed_at + self._retry_delay,
                reason="candidate_claim_conflict",
            )
        if record is None:
            return TurnAssemblyTickOutcome(
                disposition=TurnAssemblyTickDisposition.IDLE,
                tenant_id=self._tenant_id,
            )
        persisted_trace = getattr(record, "trace_context", None)
        trace = (
            persisted_trace if isinstance(persisted_trace, TraceContext) else new_trace()
        )
        with activate_trace(trace.child()) as active:
            recorder = get_flow_recorder()
            if recorder is None:
                return self._process_candidate(record, observed_at=observed_at)
            fields = {
                "tenant_id": self._tenant_id,
                "conversation_id": record.conversation_id,
                "turn_id": record.turn_id,
                "worker_id": self._worker_id,
            }
            with recorder.stage(
                event="assembly.candidate",
                stage="assemble",
                trace=active,
                fields=fields,
            ):
                outcome = self._process_candidate(record, observed_at=observed_at)
            recorder.emit(
                event="assembly.candidate.outcome",
                stage="assemble",
                status=outcome.disposition.value,
                trace=active,
                tenant_id=self._tenant_id,
                conversation_id=outcome.conversation_id,
                turn_id=outcome.turn_id,
                worker_id=self._worker_id,
            )
            return outcome

    def _process_event(
        self,
        event: AssemblyEventView,
        *,
        observed_at: datetime,
    ) -> TurnAssemblyTickOutcome:
        _validate_event_view(
            event,
            tenant_id=self._tenant_id,
            worker_id=self._worker_id,
            observed_at=observed_at,
        )
        try:
            record = self._repository.apply_leased_event(
                event_id=event.event_id,
                worker_id=self._worker_id,
                observed_at=observed_at,
                limits=self._limits,
            )
        except TurnAssemblyRetryableError:
            return self._release_event_for_retry(event, observed_at=observed_at)

        _validate_candidate_view(
            record,
            tenant_id=self._tenant_id,
            conversation_id=event.conversation_id,
        )
        return TurnAssemblyTickOutcome(
            disposition=TurnAssemblyTickDisposition.EVENT_APPLIED,
            tenant_id=self._tenant_id,
            conversation_id=event.conversation_id,
            event_id=event.event_id,
            turn_id=record.turn_id,
        )

    def _release_event_for_retry(
        self,
        event: AssemblyEventView,
        *,
        observed_at: datetime,
    ) -> TurnAssemblyTickOutcome:
        requested_due = observed_at + self._retry_delay
        try:
            released = self._repository.release_event(
                event_id=event.event_id,
                worker_id=self._worker_id,
                now=observed_at,
                due_at=requested_due,
            )
            _validate_released_event(
                released,
                tenant_id=self._tenant_id,
                event_id=event.event_id,
                conversation_id=event.conversation_id,
            )
            if released.due_at != requested_due:
                raise TurnWorkerContractError("released event changed its retry deadline")
            retry_at = released.due_at
            reason = "event_apply_conflict"
        except TurnAssemblyRetryableError:
            if event.lease_until is None:
                raise TurnWorkerContractError("claimed event lost its lease deadline") from None
            retry_at = event.lease_until
            reason = "event_lease_race"
        return TurnAssemblyTickOutcome(
            disposition=TurnAssemblyTickDisposition.RETRY_SCHEDULED,
            tenant_id=self._tenant_id,
            conversation_id=event.conversation_id,
            event_id=event.event_id,
            retry_target=TurnAssemblyRetryTarget.EVENT,
            retry_at=retry_at,
            reason_code=reason,
        )

    def _process_candidate(
        self,
        record: TurnCandidateView,
        *,
        observed_at: datetime,
    ) -> TurnAssemblyTickOutcome:
        _validate_candidate_view(
            record,
            tenant_id=self._tenant_id,
            worker_id=self._worker_id,
            observed_at=observed_at,
        )
        candidate = evaluate_candidate(record.candidate, observed_at=observed_at)
        if candidate.status == TurnAssemblyStatus.OPEN:
            return self._release_candidate_for_retry(
                record,
                observed_at=observed_at,
                due_at=min(candidate.quiet_due_at, candidate.hard_due_at),
                reason="candidate_not_due_after_claim",
            )

        snapshot = snapshot_candidate(candidate)
        try:
            completed = self._repository.complete_with_turn(
                worker_id=self._worker_id,
                candidate=candidate,
                snapshot=snapshot,
                completed_at=observed_at,
            )
        except TurnAssemblyRetryableError:
            return self._release_candidate_for_retry(
                record,
                observed_at=observed_at,
                due_at=observed_at + self._retry_delay,
                reason="candidate_complete_conflict",
            )
        _validate_candidate_view(
            completed,
            tenant_id=self._tenant_id,
            conversation_id=record.conversation_id,
            expected_candidate=candidate,
        )
        return TurnAssemblyTickOutcome(
            disposition=TurnAssemblyTickDisposition.TURN_COMPLETED,
            tenant_id=self._tenant_id,
            conversation_id=record.conversation_id,
            turn_id=record.turn_id,
        )

    def _release_candidate_for_retry(
        self,
        record: TurnCandidateView,
        *,
        observed_at: datetime,
        due_at: datetime,
        reason: ReasonCode,
    ) -> TurnAssemblyTickOutcome:
        try:
            released = self._repository.release_candidate_lease(
                turn_id=record.turn_id,
                worker_id=self._worker_id,
                now=observed_at,
                due_at=due_at,
            )
            _validate_candidate_view(
                released,
                tenant_id=self._tenant_id,
                conversation_id=record.conversation_id,
                expected_candidate=record.candidate,
            )
            if released.available_at != due_at:
                raise TurnWorkerContractError(
                    "released candidate changed its retry deadline"
                )
            retry_at = released.available_at
            retry_reason = reason
        except TurnAssemblyRetryableError:
            if record.lease_until is None:
                raise TurnWorkerContractError(
                    "claimed candidate lost its lease deadline"
                ) from None
            retry_at = record.lease_until
            retry_reason = "candidate_lease_race"
        return TurnAssemblyTickOutcome(
            disposition=TurnAssemblyTickDisposition.RETRY_SCHEDULED,
            tenant_id=self._tenant_id,
            conversation_id=record.conversation_id,
            turn_id=record.turn_id,
            retry_target=TurnAssemblyRetryTarget.CANDIDATE,
            retry_at=retry_at,
            reason_code=retry_reason,
        )

    def _poll_retry(
        self,
        *,
        retry_at: datetime,
        reason: ReasonCode,
    ) -> TurnAssemblyTickOutcome:
        return TurnAssemblyTickOutcome(
            disposition=TurnAssemblyTickDisposition.RETRY_SCHEDULED,
            tenant_id=self._tenant_id,
            retry_target=TurnAssemblyRetryTarget.POLL,
            retry_at=retry_at,
            reason_code=reason,
        )


def _validate_event_view(
    event: AssemblyEventView,
    *,
    tenant_id: str,
    worker_id: str,
    observed_at: datetime,
) -> None:
    if event.tenant_id != tenant_id:
        raise TurnWorkerContractError("claimed event crossed tenant scope")
    _validate_opaque_id(event.event_id, field_name="event_id")
    _validate_opaque_id(event.conversation_id, field_name="conversation_id")
    due_at = _validate_datetime(event.due_at, field_name="event.due_at")
    if due_at > observed_at:
        raise TurnWorkerContractError("claimed event is not due")
    if event.lease_owner != worker_id or event.lease_until is None:
        raise TurnWorkerContractError("claimed event is not leased by this worker")
    lease_until = _validate_datetime(event.lease_until, field_name="event.lease_until")
    if lease_until <= observed_at:
        raise TurnWorkerContractError("claimed event lease is already expired")


def _validate_released_event(
    event: AssemblyEventView,
    *,
    tenant_id: str,
    event_id: str,
    conversation_id: str,
) -> None:
    if (
        event.tenant_id != tenant_id
        or event.event_id != event_id
        or event.conversation_id != conversation_id
    ):
        raise TurnWorkerContractError("released event changed its scope")
    if event.lease_owner is not None or event.lease_until is not None:
        raise TurnWorkerContractError("released event retained its lease")
    _validate_datetime(event.due_at, field_name="event.due_at")


def _validate_candidate_view(
    record: TurnCandidateView,
    *,
    tenant_id: str,
    conversation_id: str | None = None,
    worker_id: str | None = None,
    observed_at: datetime | None = None,
    expected_candidate: TurnCandidate | None = None,
) -> None:
    if record.tenant_id != tenant_id or record.candidate.tenant_id != tenant_id:
        raise TurnWorkerContractError("candidate crossed tenant scope")
    if conversation_id is not None and record.conversation_id != conversation_id:
        raise TurnWorkerContractError("candidate crossed conversation scope")
    if (
        record.candidate.conversation_id != record.conversation_id
        or record.candidate.turn_id != record.turn_id
    ):
        raise TurnWorkerContractError("candidate envelope contradicts domain scope")
    _validate_opaque_id(record.turn_id, field_name="turn_id")
    _validate_opaque_id(record.conversation_id, field_name="conversation_id")
    next_due_at = _validate_datetime(
        record.next_due_at,
        field_name="candidate.next_due_at",
    )
    available_at = _validate_datetime(
        record.available_at,
        field_name="candidate.available_at",
    )
    if available_at < next_due_at:
        raise TurnWorkerContractError("candidate is available before its domain deadline")
    if expected_candidate is not None and record.candidate != expected_candidate:
        raise TurnWorkerContractError("completed record changed the supplied candidate")
    if worker_id is not None:
        if record.lease_owner != worker_id or record.lease_until is None:
            raise TurnWorkerContractError("claimed candidate is not leased by this worker")
        lease_until = _validate_datetime(
            record.lease_until,
            field_name="candidate.lease_until",
        )
        if observed_at is None or lease_until <= observed_at:
            raise TurnWorkerContractError("claimed candidate lease is already expired")
        if available_at > observed_at:
            raise TurnWorkerContractError("claimed candidate is not available")
    elif record.lease_owner is not None or record.lease_until is not None:
        raise TurnWorkerContractError("unclaimed candidate unexpectedly retained a lease")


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
