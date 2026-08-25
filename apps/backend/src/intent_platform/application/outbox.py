from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import Field, TypeAdapter, model_validator

from intent_platform.domain.base import ContractModel, OpaqueId, ReasonCode, UtcDateTime
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.observability import (
    TraceContext,
    activate_trace,
    get_flow_recorder,
    new_trace,
)

_OPAQUE_ID_ADAPTER = TypeAdapter(OpaqueId)
_UTC_DATETIME_ADAPTER = TypeAdapter(UtcDateTime)


class OutboxRetryableError(RuntimeError):
    """Provider-neutral lease or write conflict which is safe to retry."""


class OutboxCompletionProjectionError(RuntimeError):
    """Post-mutation completion projection was rejected before it became durable."""


class OutboxExecutionError(RuntimeError):
    """The executor failed in a way that may be retried under the same command id."""


class OutboxPermanentError(RuntimeError):
    """The executor rejected the command outright; retrying cannot change the answer."""


class OutboxContractError(ValueError):
    """A repository result crossed a scope, lease, or command contract."""


class OutboxEntryStatus(StrEnum):
    PENDING = "pending"
    LEASED = "leased"
    COMPLETED = "completed"
    DEAD_LETTER = "dead_letter"


class OutboxEntryView(Protocol):
    @property
    def tenant_id(self) -> str: ...

    @property
    def run_id(self) -> str: ...

    @property
    def command_id(self) -> str: ...

    @property
    def idempotency_key(self) -> str: ...

    @property
    def status(self) -> OutboxEntryStatus: ...

    @property
    def command(self) -> ActionCommand: ...

    @property
    def attempt_count(self) -> int: ...

    @property
    def available_at(self) -> datetime: ...

    @property
    def lease_owner(self) -> str | None: ...

    @property
    def lease_until(self) -> datetime | None: ...


class ActionOutboxRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def claim_due_command(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> OutboxEntryView | None: ...

    def find_receipt(self, *, idempotency_key: object) -> ExecutionReceipt | None: ...

    def complete_with_receipt(
        self,
        *,
        command_id: object,
        worker_id: object,
        receipt: ExecutionReceipt,
        completed_at: datetime,
    ) -> OutboxEntryView: ...

    def release_for_retry(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> OutboxEntryView: ...

    def dead_letter(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> OutboxEntryView: ...


class ActionExecutionPort(Protocol):
    def execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt: ...


class OutboxTickDisposition(StrEnum):
    IDLE = "idle"
    COMMAND_EXECUTED = "command_executed"
    RECEIPT_REPLAYED = "receipt_replayed"
    RETRY_SCHEDULED = "retry_scheduled"
    DEAD_LETTERED = "dead_lettered"


class OutboxTickOutcome(ContractModel):
    disposition: OutboxTickDisposition
    tenant_id: OpaqueId
    run_id: OpaqueId | None = None
    command_id: OpaqueId | None = None
    attempt_count: Annotated[int, Field(ge=0)] | None = None
    receipt_status: ReceiptStatus | None = None
    receipt_id: OpaqueId | None = None
    reconciliation_required: bool = False
    retry_at: UtcDateTime | None = None
    reason_code: ReasonCode | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> OutboxTickOutcome:
        if self.disposition == OutboxTickDisposition.IDLE:
            if any(
                value is not None
                for value in (
                    self.run_id,
                    self.command_id,
                    self.attempt_count,
                    self.receipt_status,
                    self.receipt_id,
                    self.retry_at,
                    self.reason_code,
                )
            ):
                raise ValueError("idle tick cannot identify work")
            if self.reconciliation_required:
                raise ValueError("idle tick cannot require reconciliation")
            return self
        if self.run_id is None or self.command_id is None or self.attempt_count is None:
            raise ValueError("a claimed tick must identify its run, command, and attempt")
        executed = {
            OutboxTickDisposition.COMMAND_EXECUTED,
            OutboxTickDisposition.RECEIPT_REPLAYED,
        }
        if self.disposition in executed:
            if self.receipt_status is None:
                raise ValueError("an executed tick requires its receipt status")
            if self.retry_at is not None:
                raise ValueError("an executed tick cannot also schedule a retry")
            if self.reconciliation_required and self.receipt_status != ReceiptStatus.AMBIGUOUS:
                raise ValueError("only an ambiguous receipt requires reconciliation")
            return self
        if self.receipt_status is not None or self.receipt_id is not None:
            raise ValueError("an unexecuted tick cannot carry a receipt status")
        if self.reconciliation_required:
            raise ValueError("an unexecuted tick cannot require reconciliation")
        if self.reason_code is None:
            raise ValueError("a retry or dead letter requires a reason")
        if (self.disposition == OutboxTickDisposition.RETRY_SCHEDULED) != (
            self.retry_at is not None
        ):
            raise ValueError("exactly a scheduled retry carries a retry time")
        return self


class ActionOutboxWorker:
    """One deterministic outbox tick; process supervision owns the outer loop.

    Delivery is at-least-once against a stable command id: the worker asks for an
    existing receipt before it executes, so a crash between a successful mutation
    and its completion write replays the receipt instead of mutating twice. An
    ambiguous receipt is never retried either — it may already have mutated, so it
    completes and is flagged for reconciliation.
    """

    def __init__(
        self,
        repository: ActionOutboxRepository,
        executor: ActionExecutionPort,
        *,
        worker_id: str,
        lease_duration: timedelta = timedelta(seconds=30),
        base_retry_delay: timedelta = timedelta(seconds=1),
        max_retry_delay: timedelta = timedelta(seconds=60),
        max_attempts: int = 5,
    ) -> None:
        self._repository = repository
        self._executor = executor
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

    def process_once(self, now: datetime) -> OutboxTickOutcome:
        observed_at = _validate_datetime(now, field_name="now")
        try:
            entry = self._repository.claim_due_command(
                worker_id=self._worker_id,
                now=observed_at,
                lease_until=observed_at + self._lease_duration,
            )
        except OutboxRetryableError:
            return OutboxTickOutcome(
                disposition=OutboxTickDisposition.IDLE,
                tenant_id=self._tenant_id,
            )
        if entry is None:
            return OutboxTickOutcome(
                disposition=OutboxTickDisposition.IDLE,
                tenant_id=self._tenant_id,
            )
        _validate_claimed_entry(
            entry,
            tenant_id=self._tenant_id,
            worker_id=self._worker_id,
            observed_at=observed_at,
        )
        persisted_trace = getattr(entry, "trace_context", None)
        trace = persisted_trace if isinstance(persisted_trace, TraceContext) else new_trace()
        with activate_trace(trace.child()) as active:
            recorder = get_flow_recorder()
            if recorder is None:
                return self._dispatch(entry, observed_at=observed_at)
            fields = {
                "tenant_id": self._tenant_id,
                "run_id": entry.run_id,
                "command_id": entry.command_id,
                "worker_id": self._worker_id,
                "attempt": entry.attempt_count,
            }
            with recorder.stage(
                event="command.dispatch",
                stage="execute",
                trace=active,
                fields=fields,
            ):
                outcome = self._dispatch(entry, observed_at=observed_at)
            recorder.emit(
                event=(
                    "command.receipt.outcome"
                    if outcome.receipt_status is not None
                    else "command.execute.outcome"
                ),
                stage="receipt" if outcome.receipt_status is not None else "execute",
                status=(
                    outcome.receipt_status.value
                    if outcome.receipt_status is not None
                    else outcome.disposition.value
                ),
                trace=active,
                tenant_id=self._tenant_id,
                run_id=outcome.run_id,
                command_id=outcome.command_id,
                receipt_id=outcome.receipt_id,
                worker_id=self._worker_id,
                attempt=outcome.attempt_count,
                action_name=entry.command.action.value,
            )
            return outcome

    def _dispatch(
        self,
        entry: OutboxEntryView,
        *,
        observed_at: datetime,
    ) -> OutboxTickOutcome:
        try:
            replayed = self._repository.find_receipt(idempotency_key=entry.idempotency_key)
        except OutboxRetryableError:
            return self._schedule_retry(
                entry,
                observed_at=observed_at,
                reason="receipt_lookup_conflict",
            )
        if replayed is not None:
            _validate_receipt(replayed, entry)
            return self._complete(
                entry,
                replayed,
                observed_at=observed_at,
                disposition=OutboxTickDisposition.RECEIPT_REPLAYED,
            )
        try:
            receipt = self._executor.execute(entry.command, now=observed_at)
        except OutboxPermanentError:
            return self._dead_letter(
                entry,
                observed_at=observed_at,
                reason="executor_rejected_command",
            )
        except OutboxExecutionError:
            return self._schedule_retry(
                entry,
                observed_at=observed_at,
                reason="executor_failed",
            )
        _validate_receipt(receipt, entry)
        return self._complete(
            entry,
            receipt,
            observed_at=observed_at,
            disposition=OutboxTickDisposition.COMMAND_EXECUTED,
        )

    def _complete(
        self,
        entry: OutboxEntryView,
        receipt: ExecutionReceipt,
        *,
        observed_at: datetime,
        disposition: OutboxTickDisposition,
    ) -> OutboxTickOutcome:
        # Executor adapters may obtain a fresh authoritative timestamp after the
        # worker captured its tick clock. Completion, lease fencing, and retry
        # bookkeeping must never be evaluated before the resulting Receipt.
        completion_at = max(observed_at, receipt.meta.created_at)
        try:
            completed = self._repository.complete_with_receipt(
                command_id=entry.command_id,
                worker_id=self._worker_id,
                receipt=receipt,
                completed_at=completion_at,
            )
        except OutboxRetryableError:
            # The mutation is already durable; only the bookkeeping write lost its
            # race. Re-claiming replays the receipt rather than mutating again.
            return self._schedule_retry(
                entry,
                observed_at=completion_at,
                reason="completion_write_conflict",
                enforce_execution_attempt_limit=False,
            )
        except OutboxCompletionProjectionError:
            # Completion may build strict receipt-backed delivery projections.
            # A rejected projection must fail closed without taking down the
            # worker process or claiming that the command completed. The action
            # may already be durable, so recovery must keep replaying the stable
            # idempotency key rather than dead-lettering on the execution budget.
            # This dedicated exception also leaves unrelated programmer and
            # storage-contract errors visible to process supervision.
            return self._schedule_retry(
                entry,
                observed_at=completion_at,
                reason="completion_projection_failed",
                enforce_execution_attempt_limit=False,
            )
        if completed.status != OutboxEntryStatus.COMPLETED:
            raise OutboxContractError("completed entry did not reach a completed status")
        return OutboxTickOutcome(
            disposition=disposition,
            tenant_id=self._tenant_id,
            run_id=entry.run_id,
            command_id=entry.command_id,
            attempt_count=entry.attempt_count,
            receipt_status=receipt.status,
            receipt_id=receipt.receipt_id,
            reconciliation_required=receipt.reconciliation_required,
        )

    def _schedule_retry(
        self,
        entry: OutboxEntryView,
        *,
        observed_at: datetime,
        reason: ReasonCode,
        enforce_execution_attempt_limit: bool = True,
    ) -> OutboxTickOutcome:
        if enforce_execution_attempt_limit and entry.attempt_count >= self._max_attempts:
            return self._dead_letter(
                entry,
                observed_at=observed_at,
                reason="retry_budget_exhausted",
            )
        available_at = observed_at + self._backoff(entry.attempt_count)
        try:
            released = self._repository.release_for_retry(
                command_id=entry.command_id,
                worker_id=self._worker_id,
                now=observed_at,
                available_at=available_at,
                reason_code=reason,
            )
        except OutboxRetryableError:
            if entry.lease_until is None:
                raise OutboxContractError("claimed command lost its lease deadline") from None
            # Another worker already owns the lease; recovery happens when it expires.
            return OutboxTickOutcome(
                disposition=OutboxTickDisposition.RETRY_SCHEDULED,
                tenant_id=self._tenant_id,
                run_id=entry.run_id,
                command_id=entry.command_id,
                attempt_count=entry.attempt_count,
                retry_at=entry.lease_until,
                reason_code="lease_race",
            )
        if released.status != OutboxEntryStatus.PENDING:
            raise OutboxContractError("released command did not return to pending")
        if released.available_at != available_at:
            raise OutboxContractError("released command changed its retry deadline")
        return OutboxTickOutcome(
            disposition=OutboxTickDisposition.RETRY_SCHEDULED,
            tenant_id=self._tenant_id,
            run_id=entry.run_id,
            command_id=entry.command_id,
            attempt_count=entry.attempt_count,
            retry_at=released.available_at,
            reason_code=reason,
        )

    def _dead_letter(
        self,
        entry: OutboxEntryView,
        *,
        observed_at: datetime,
        reason: ReasonCode,
    ) -> OutboxTickOutcome:
        try:
            dead = self._repository.dead_letter(
                command_id=entry.command_id,
                worker_id=self._worker_id,
                now=observed_at,
                reason_code=reason,
            )
        except OutboxRetryableError:
            if entry.lease_until is None:
                raise OutboxContractError("claimed command lost its lease deadline") from None
            # The transaction may have aborted or its commit result may be
            # unknown.  In both cases the only safe bounded recovery is to let
            # this exact lease expire, then re-claim and inspect durable state.
            return OutboxTickOutcome(
                disposition=OutboxTickDisposition.RETRY_SCHEDULED,
                tenant_id=self._tenant_id,
                run_id=entry.run_id,
                command_id=entry.command_id,
                attempt_count=entry.attempt_count,
                retry_at=entry.lease_until,
                reason_code="dead_letter_write_conflict",
            )
        if dead.status != OutboxEntryStatus.DEAD_LETTER:
            raise OutboxContractError("dead-lettered command did not leave the queue")
        return OutboxTickOutcome(
            disposition=OutboxTickDisposition.DEAD_LETTERED,
            tenant_id=self._tenant_id,
            run_id=entry.run_id,
            command_id=entry.command_id,
            attempt_count=entry.attempt_count,
            reason_code=reason,
        )

    def _backoff(self, attempt_count: int) -> timedelta:
        exponent = max(attempt_count - 1, 0)
        scaled: timedelta = self._base_retry_delay * (2**exponent)
        return scaled if scaled < self._max_retry_delay else self._max_retry_delay


def _validate_claimed_entry(
    entry: OutboxEntryView,
    *,
    tenant_id: str,
    worker_id: str,
    observed_at: datetime,
) -> None:
    if entry.tenant_id != tenant_id or entry.command.meta.tenant_id != tenant_id:
        raise OutboxContractError("claimed command crossed tenant scope")
    if entry.command.meta.run_id != entry.run_id:
        raise OutboxContractError("claimed command envelope contradicts its run")
    if entry.command.command_id != entry.command_id:
        raise OutboxContractError("claimed command envelope contradicts its command id")
    if entry.command.idempotency_key != entry.idempotency_key:
        raise OutboxContractError("claimed command envelope contradicts its idempotency key")
    if entry.status != OutboxEntryStatus.LEASED:
        raise OutboxContractError("claimed command is not leased")
    if entry.attempt_count < 1:
        raise OutboxContractError("claimed command did not record its attempt")
    available_at = _validate_datetime(entry.available_at, field_name="entry.available_at")
    if available_at > observed_at:
        raise OutboxContractError("claimed command is not due")
    if entry.lease_owner != worker_id or entry.lease_until is None:
        raise OutboxContractError("claimed command is not leased by this worker")
    lease_until = _validate_datetime(entry.lease_until, field_name="entry.lease_until")
    if lease_until <= observed_at:
        raise OutboxContractError("claimed command lease is already expired")


def _validate_receipt(receipt: ExecutionReceipt, entry: OutboxEntryView) -> None:
    if receipt.meta.tenant_id != entry.tenant_id or receipt.meta.run_id != entry.run_id:
        raise OutboxContractError("receipt crossed the command run scope")
    if receipt.command_ref != entry.command.to_ref():
        raise OutboxContractError("receipt attests another command")
    if receipt.idempotency_key != entry.idempotency_key:
        raise OutboxContractError("receipt idempotency key mismatch")
    if receipt.action_binding_ref != entry.command.action_binding_ref:
        raise OutboxContractError("receipt action binding mismatch")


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
