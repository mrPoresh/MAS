from __future__ import annotations

from typing import Annotated

from pydantic import Field, model_validator

from intent_platform.application.outbox import OutboxEntryStatus, OutboxRetryableError
from intent_platform.domain.base import (
    ContractModel,
    OpaqueId,
    ReasonCode,
    SchemaVersion,
    UtcDateTime,
)
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.observability.context import TraceContext


class ActionOutboxEntry(ContractModel):
    """Storage envelope for one durable command and its dispatch lease.

    The command row *is* the outbox row: its unique tenant-scoped idempotency key
    is what makes redelivery safe, so dispatch state never lives apart from the
    command it dispatches.
    """

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    run_id: OpaqueId
    command_id: OpaqueId
    idempotency_key: OpaqueId
    status: OutboxEntryStatus = OutboxEntryStatus.PENDING
    command: ActionCommand
    attempt_count: Annotated[int, Field(ge=0)] = 0
    available_at: UtcDateTime
    lease_owner: OpaqueId | None = None
    lease_until: UtcDateTime | None = None
    receipt_id: OpaqueId | None = None
    last_reason_code: ReasonCode | None = None
    created_at: UtcDateTime
    updated_at: UtcDateTime
    trace_context: TraceContext | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_envelope(self) -> ActionOutboxEntry:
        if (
            self.command.meta.tenant_id != self.tenant_id
            or self.command.meta.run_id != self.run_id
        ):
            raise ValueError("outbox envelope scope must match its domain command")
        if self.command.command_id != self.command_id:
            raise ValueError("outbox envelope must carry its own command id")
        if self.command.idempotency_key != self.idempotency_key:
            raise ValueError("outbox envelope must carry its own idempotency key")
        if self.updated_at < self.created_at:
            raise ValueError("outbox updated_at cannot precede created_at")
        if (self.lease_owner is None) != (self.lease_until is None):
            raise ValueError("outbox lease owner and expiry must move together")
        if self.status == OutboxEntryStatus.LEASED:
            if self.lease_owner is None or self.lease_until is None:
                raise ValueError("leased outbox entry requires owner and expiry")
            if self.lease_until <= self.updated_at:
                raise ValueError("outbox lease must expire after updated_at")
            if self.attempt_count < 1:
                raise ValueError("leased outbox entry must record its attempt")
        elif self.lease_owner is not None:
            raise ValueError("only a leased outbox entry may retain lease fields")
        if self.status == OutboxEntryStatus.COMPLETED:
            if self.receipt_id is None:
                raise ValueError("completed outbox entry requires its receipt")
        elif self.receipt_id is not None:
            raise ValueError("only a completed outbox entry may retain a receipt")
        if self.status == OutboxEntryStatus.DEAD_LETTER and self.last_reason_code is None:
            raise ValueError("dead-lettered outbox entry requires a reason")
        return self


class ExecutionReceiptRecord(ContractModel):
    """Storage envelope that lifts a receipt's scope out of its artifact meta.

    The tenant-scoped idempotency lookup is the whole point of the record: it is
    what lets a redelivered command find the proof that it already ran.
    """

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    run_id: OpaqueId
    command_id: OpaqueId
    receipt_id: OpaqueId
    idempotency_key: OpaqueId
    receipt: ExecutionReceipt
    created_at: UtcDateTime
    trace_context: TraceContext | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_envelope(self) -> ExecutionReceiptRecord:
        if (
            self.receipt.meta.tenant_id != self.tenant_id
            or self.receipt.meta.run_id != self.run_id
        ):
            raise ValueError("receipt envelope scope must match its domain receipt")
        if self.receipt.receipt_id != self.receipt_id:
            raise ValueError("receipt envelope must carry its own receipt id")
        if self.receipt.idempotency_key != self.idempotency_key:
            raise ValueError("receipt envelope must carry its own idempotency key")
        return self


class OutboxPersistenceError(RuntimeError):
    """Base failure for the durable action outbox."""


class OutboxLeaseConflict(OutboxPersistenceError, OutboxRetryableError):
    def __init__(self, tenant_id: str, command_id: str) -> None:
        self.tenant_id = tenant_id
        self.command_id = command_id
        super().__init__(
            f"command {command_id!r} is not leased by this worker in {tenant_id!r}"
        )


class OutboxReceiptConflict(OutboxPersistenceError):
    def __init__(self, tenant_id: str, idempotency_key: str) -> None:
        self.tenant_id = tenant_id
        self.idempotency_key = idempotency_key
        super().__init__(
            f"receipt idempotency key {idempotency_key!r} is already bound to "
            f"another outcome in tenant {tenant_id!r}"
        )


class MalformedOutboxStorage(OutboxPersistenceError):
    """Stored outbox data does not satisfy the authoritative BSON contract."""
