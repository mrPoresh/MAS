from __future__ import annotations

from typing import Annotated

from pydantic import Field, model_validator

from intent_platform.application.run_audit import RunAudit
from intent_platform.application.run_launch_worker import RunLaunchRetryableError
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import (
    ContractModel,
    OpaqueId,
    ReasonCode,
    SchemaVersion,
    UtcDateTime,
)
from intent_platform.domain.context import RunContext, TurnSnapshot


class SealedTurnRecord(ContractModel):
    """Storage envelope for one sealed turn and its run-launch lease.

    A freshly sealed turn carries no dispatch state at all: the assembly worker
    writes only the snapshot. Dispatch fields appear the first time a launcher
    claims it, which is why every one of them is optional here.
    """

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    snapshot: TurnSnapshot
    run_id: OpaqueId | None = None
    attempt_count: Annotated[int, Field(ge=0)] = 0
    available_at: UtcDateTime | None = None
    lease_owner: OpaqueId | None = None
    lease_until: UtcDateTime | None = None
    dead_lettered_at: UtcDateTime | None = None
    last_reason_code: ReasonCode | None = None

    @model_validator(mode="after")
    def validate_envelope(self) -> SealedTurnRecord:
        if (
            self.snapshot.tenant_id != self.tenant_id
            or self.snapshot.conversation_id != self.conversation_id
            or self.snapshot.turn_id != self.turn_id
        ):
            raise ValueError("sealed turn envelope scope must match its snapshot")
        if (self.lease_owner is None) != (self.lease_until is None):
            raise ValueError("sealed turn lease owner and expiry must move together")
        if self.lease_owner is not None and self.attempt_count < 1:
            raise ValueError("a leased sealed turn must record its attempt")
        if self.run_id is not None and self.lease_owner is not None:
            raise ValueError("a launched sealed turn cannot retain a lease")
        if self.dead_lettered_at is not None and (
            self.lease_owner is not None or self.run_id is not None
        ):
            # Dead lettering is terminal and only ever reached from the retry
            # path, so the turn has neither a live lease nor a launched run.
            raise ValueError("a dead-lettered sealed turn holds no lease and no run")
        return self


class RunRecord(ContractModel):
    """Durable record of one launched run, the fence it reached, and its trace.

    The audit projection is written here rather than re-derived on read: an
    inspector must show what the run actually decided, not what replaying it
    today would decide.
    """

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    run_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    context: RunContext
    fence: ActiveRunFence
    reason_code: ReasonCode
    audit: RunAudit | None = None
    created_at: UtcDateTime

    @model_validator(mode="after")
    def validate_record(self) -> RunRecord:
        if (
            self.context.tenant_id != self.tenant_id
            or self.context.run_id != self.run_id
            or self.context.conversation_id != self.conversation_id
            or self.context.turn_id != self.turn_id
        ):
            raise ValueError("run record scope must match its run context")
        if (
            self.fence.tenant_id != self.tenant_id
            or self.fence.run_id != self.run_id
            or self.fence.conversation_id != self.conversation_id
            or self.fence.turn_id != self.turn_id
        ):
            raise ValueError("run record scope must match its run fence")
        return self


class RunPersistenceError(RuntimeError):
    """Base failure for the durable sealed-turn and run store."""


class SealedTurnLeaseConflict(RunPersistenceError, RunLaunchRetryableError):
    def __init__(self, tenant_id: str, turn_id: str) -> None:
        self.tenant_id = tenant_id
        self.turn_id = turn_id
        super().__init__(
            f"sealed turn {turn_id!r} is not leased by this worker in {tenant_id!r}"
        )


class MalformedRunStorage(RunPersistenceError):
    """Stored sealed-turn or run data does not satisfy the BSON contract."""
