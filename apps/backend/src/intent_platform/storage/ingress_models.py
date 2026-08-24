from __future__ import annotations

import json
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from intent_platform.application.turn_worker import TurnAssemblyRetryableError
from intent_platform.domain.assembly import TurnCandidate
from intent_platform.domain.base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    SchemaVersion,
    UtcDateTime,
    fingerprint_text,
)
from intent_platform.observability.context import TraceContext
from intent_platform.storage.identity import normalize_email

SourceName = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$"),
]
LanguageCode = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z]{2}(?:-[A-Z]{2})?$"),
]


class IdentityPinKind(StrEnum):
    EMAIL_LOOKUP = "email_lookup"
    IDENTITY_REF = "identity_ref"


class AssemblyEventType(StrEnum):
    TURN_ASSEMBLY_REQUESTED = "turn_assembly_requested"


class AssemblyEventStatus(StrEnum):
    PENDING = "pending"
    LEASED = "leased"
    COMPLETED = "completed"
    DEAD_LETTER = "dead_letter"


class TrustedIdentityPin(ContractModel):
    """Resolved user plus non-secret provenance from a trusted ingress boundary."""

    kind: IdentityPinKind
    user_id: OpaqueId
    email_fingerprint: Fingerprint | None = None
    identity_ref: OpaqueId | None = None

    @model_validator(mode="after")
    def validate_provenance(self) -> TrustedIdentityPin:
        if self.kind == IdentityPinKind.EMAIL_LOOKUP:
            if self.email_fingerprint is None or self.identity_ref is not None:
                raise ValueError("email identity pin requires only an email fingerprint")
        elif self.email_fingerprint is not None or self.identity_ref is None:
            raise ValueError("identity-ref pin requires only an explicit identity ref")
        return self

    @classmethod
    def from_trusted_email(cls, *, user_id: str, email: str) -> TrustedIdentityPin:
        return cls(
            kind=IdentityPinKind.EMAIL_LOOKUP,
            user_id=user_id,
            email_fingerprint=fingerprint_trusted_email(email),
        )


class InboundPersistRequest(ContractModel):
    source: SourceName
    source_event_id: OpaqueId
    conversation_key: OpaqueId
    identity: TrustedIdentityPin
    source_language: LanguageCode
    message_text: Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
    received_at: UtcDateTime
    idempotency_key: OpaqueId
    trace_context: TraceContext | None = Field(default=None, exclude=True)

    def idempotency_fingerprint(self) -> Fingerprint:
        """Fingerprint semantic ingress data while ignoring retry arrival time."""

        payload = json.dumps(
            self.model_dump(
                mode="json",
                exclude={"received_at", "trace_context"},
            ),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return fingerprint_text(payload)


class ConversationBindingRecord(ContractModel):
    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    source: SourceName
    conversation_key: OpaqueId
    conversation_id: OpaqueId
    identity: TrustedIdentityPin
    created_at: UtcDateTime


class IngressReceiptRecord(ContractModel):
    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    receipt_id: OpaqueId
    source: SourceName
    source_event_id: OpaqueId
    idempotency_key: OpaqueId
    request_fingerprint: Fingerprint
    conversation_id: OpaqueId
    message_id: OpaqueId
    assembly_event_id: OpaqueId
    conversation_revision: Annotated[int, Field(ge=1)]
    message_sequence: Annotated[int, Field(ge=1)]
    identity: TrustedIdentityPin
    received_at: UtcDateTime
    persisted_at: UtcDateTime
    trace_context: TraceContext | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_timestamps(self) -> IngressReceiptRecord:
        if self.persisted_at < self.received_at:
            raise ValueError("ingress cannot persist before server receipt")
        return self


class AssemblySchedulingEvent(ContractModel):
    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    event_id: OpaqueId
    event_type: AssemblyEventType = AssemblyEventType.TURN_ASSEMBLY_REQUESTED
    status: AssemblyEventStatus = AssemblyEventStatus.PENDING
    conversation_id: OpaqueId
    trigger_message_id: OpaqueId
    target_revision: Annotated[int, Field(ge=1)]
    high_watermark: Annotated[int, Field(ge=1)]
    due_at: UtcDateTime
    lease_owner: OpaqueId | None = None
    lease_until: UtcDateTime | None = None
    completed_turn_id: OpaqueId | None = None
    attempt_count: Annotated[int, Field(ge=0)] = 0
    created_at: UtcDateTime
    updated_at: UtcDateTime
    trace_context: TraceContext | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_lifecycle(self) -> AssemblySchedulingEvent:
        if self.updated_at < self.created_at:
            raise ValueError("assembly event updated_at cannot precede created_at")
        if self.due_at < self.created_at:
            raise ValueError("assembly event due_at cannot precede creation")
        if self.high_watermark > self.target_revision:
            raise ValueError("assembly high watermark cannot exceed target revision")
        has_complete_lease = self.lease_owner is not None and self.lease_until is not None
        if self.status == AssemblyEventStatus.LEASED:
            if not has_complete_lease:
                raise ValueError("leased assembly event requires owner and expiry")
            if self.lease_until is not None and self.lease_until <= self.updated_at:
                raise ValueError("assembly event lease must expire after updated_at")
        elif self.lease_owner is not None or self.lease_until is not None:
            raise ValueError("only a leased assembly event may retain lease fields")
        if self.status == AssemblyEventStatus.COMPLETED:
            if self.completed_turn_id is None:
                raise ValueError("completed assembly event requires a turn id")
        elif self.completed_turn_id is not None:
            raise ValueError("only a completed assembly event may retain a turn id")
        return self


class IngressPersistResult(ContractModel):
    tenant_id: OpaqueId
    receipt_id: OpaqueId
    conversation_id: OpaqueId
    message_id: OpaqueId
    assembly_event_id: OpaqueId
    conversation_revision: Annotated[int, Field(ge=1)]
    message_sequence: Annotated[int, Field(ge=1)]
    replayed: bool


class TurnCandidateRecord(ContractModel):
    """Storage envelope for a durable domain candidate and its worker lease."""

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    candidate: TurnCandidate
    next_due_at: UtcDateTime
    available_at: UtcDateTime
    lease_owner: OpaqueId | None = None
    lease_until: UtcDateTime | None = None
    snapshot_id: OpaqueId | None = None
    created_at: UtcDateTime
    updated_at: UtcDateTime
    trace_context: TraceContext | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_storage_envelope(self) -> TurnCandidateRecord:
        if (
            self.candidate.tenant_id != self.tenant_id
            or self.candidate.conversation_id != self.conversation_id
            or self.candidate.turn_id != self.turn_id
        ):
            raise ValueError("candidate envelope scope must match its domain candidate")
        if self.updated_at < self.created_at:
            raise ValueError("candidate updated_at cannot precede created_at")
        expected_due = (
            min(self.candidate.quiet_due_at, self.candidate.hard_due_at)
            if self.candidate.status.value == "open"
            else self.candidate.closed_at
        )
        if expected_due is None or self.next_due_at != expected_due:
            raise ValueError("candidate next_due_at must match its domain deadline")
        if self.available_at < self.next_due_at:
            raise ValueError("candidate cannot be available before its domain deadline")
        has_complete_lease = self.lease_owner is not None and self.lease_until is not None
        if (self.lease_owner is None) != (self.lease_until is None):
            raise ValueError("candidate lease owner and expiry must move together")
        if (
            has_complete_lease
            and self.lease_until is not None
            and self.lease_until <= self.updated_at
        ):
            raise ValueError("candidate lease must expire after updated_at")
        if self.snapshot_id is not None:
            if self.candidate.status.value != "closed":
                raise ValueError("snapshotted candidate must be closed")
            if has_complete_lease:
                raise ValueError("snapshotted candidate cannot retain a lease")
        return self


class IngressPersistenceError(RuntimeError):
    """Base failure for the persist-first ingress boundary."""


class IngressIdempotencyConflict(IngressPersistenceError):
    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        super().__init__("ingress replay keys are already bound to a different request")


class ConversationBindingConflict(IngressPersistenceError):
    def __init__(self, tenant_id: str, source: str, conversation_key: str) -> None:
        self.tenant_id = tenant_id
        self.source = source
        self.conversation_key = conversation_key
        super().__init__(
            "conversation binding identity conflict for "
            f"tenant {tenant_id!r}, source {source!r}, key {conversation_key!r}"
        )


class IngressConcurrencyError(IngressPersistenceError, TurnAssemblyRetryableError):
    def __init__(self, tenant_id: str, conversation_id: str) -> None:
        self.tenant_id = tenant_id
        self.conversation_id = conversation_id
        super().__init__(
            f"concurrent ingress update for {conversation_id!r} in tenant {tenant_id!r}"
        )


class AssemblyLeaseConflict(IngressPersistenceError, TurnAssemblyRetryableError):
    def __init__(self, tenant_id: str, event_id: str) -> None:
        self.tenant_id = tenant_id
        self.event_id = event_id
        super().__init__(
            f"assembly event {event_id!r} is not leased by this worker in {tenant_id!r}"
        )


class MalformedIngressStorage(IngressPersistenceError):
    """Stored ingress data does not satisfy the authoritative BSON contract."""


class MongoTransactionRequired(IngressPersistenceError):
    def __init__(self) -> None:
        super().__init__("persist-first ingress requires MongoDB transaction support")


def fingerprint_trusted_email(email: str) -> Fingerprint:
    """Return a stable audit fingerprint without persisting raw email PII."""

    return fingerprint_text(normalize_email(email))


def utc_now() -> datetime:
    """Default injectable clock kept here to make persistence retry tests deterministic."""

    from datetime import UTC

    return datetime.now(UTC)
