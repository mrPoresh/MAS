from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from typing import Annotated, Literal, Protocol

from pydantic import Field, StringConstraints, ValidationError, model_validator

from intent_platform.application.action_pipeline import ActionPipelineDisposition
from intent_platform.application.outbox import OutboxEntryStatus
from intent_platform.application.run_audit import RunAudit
from intent_platform.domain.base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    ReasonCode,
    UtcDateTime,
)
from intent_platform.domain.enums import (
    ActionName,
    ReceiptStatus,
    RunStatus,
    TurnCloseReason,
)
from intent_platform.storage.errors import IdentityRepositoryError, InvalidLookupKey
from intent_platform.storage.identity import NormalizedEmail
from intent_platform.storage.run_models import RunPersistenceError

LanguageCode = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")]
MessageText = Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
ConversationCursorToken = Annotated[
    str,
    StringConstraints(min_length=1, max_length=1_024, pattern=r"^[A-Za-z0-9_-]+$"),
]

_CURSOR_TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,1024}$")


class ConversationSortField(StrEnum):
    """Allowlisted persisted fields that support deterministic keyset order."""

    UPDATED_AT = "updated_at"
    CONVERSATION_ID = "conversation_id"


class ConversationSortDirection(StrEnum):
    ASC = "asc"
    DESC = "desc"


class ConversationListSpec(ContractModel):
    """Strict filters and order for one tenant-scoped admin listing.

    Email is deliberately an exact normalized identity lookup.  Global email
    sorting is not part of this contract: email belongs to the mutable user
    record rather than the conversation and cannot be keyset-ordered safely by
    the conversation adapter.
    """

    email: NormalizedEmail | None = None
    user_id: OpaqueId | None = None
    conversation_id: OpaqueId | None = None
    requires_operator: bool | None = None
    preferred_language: LanguageCode | None = None
    sort_by: ConversationSortField = ConversationSortField.UPDATED_AT
    sort_direction: ConversationSortDirection = ConversationSortDirection.DESC


class ConversationListCursor(ContractModel):
    """Versioned keyset position bound to tenant, filters, and sort semantics."""

    schema_version: Literal["1.0"] = "1.0"
    tenant_id: OpaqueId
    query_fingerprint: Fingerprint
    sort_by: ConversationSortField
    sort_direction: ConversationSortDirection
    conversation_id: OpaqueId
    updated_at: UtcDateTime | None = None

    @model_validator(mode="after")
    def validate_position_shape(self) -> ConversationListCursor:
        if self.sort_by == ConversationSortField.UPDATED_AT:
            if self.updated_at is None:
                raise ValueError("updated_at order requires an updated_at cursor value")
        elif self.updated_at is not None:
            raise ValueError("conversation_id order cannot carry an updated_at cursor value")
        return self


def encode_conversation_cursor(cursor: ConversationListCursor) -> str:
    """Encode a validated cursor without turning it into an authority token."""

    if not isinstance(cursor, ConversationListCursor):
        raise TypeError("conversation cursor must be a strict cursor")
    payload = cursor.model_dump_json().encode("utf-8")
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    if _CURSOR_TOKEN.fullmatch(token) is None:
        raise ValueError("encoded conversation cursor has an invalid shape")
    return token


def decode_conversation_cursor(token: str) -> ConversationListCursor:
    """Decode only the bounded canonical cursor shape; never accept raw query data."""

    if type(token) is not str or _CURSOR_TOKEN.fullmatch(token) is None:
        raise ValueError("conversation cursor token has an invalid shape")
    padding = "=" * (-len(token) % 4)
    try:
        payload = base64.b64decode(
            token + padding,
            altchars=b"-_",
            validate=True,
        )
        if len(payload) > 768:
            raise ValueError("conversation cursor payload is too large")
        return ConversationListCursor.model_validate_json(payload, strict=True)
    except (binascii.Error, UnicodeError, ValidationError) as exc:
        raise ValueError("conversation cursor token is invalid") from exc


class ConversationSummary(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    user_id: OpaqueId
    user_email: NormalizedEmail
    preferred_language: LanguageCode
    revision: Annotated[int, Field(ge=1)]
    last_message_sequence: Annotated[int, Field(ge=0)]
    requires_operator: bool
    created_at: UtcDateTime
    updated_at: UtcDateTime


class ConversationPage(ContractModel):
    """One deterministic tenant-scoped page over the current live records."""

    tenant_id: OpaqueId
    items: tuple[ConversationSummary, ...]
    sort_by: ConversationSortField
    sort_direction: ConversationSortDirection
    next_cursor: ConversationCursorToken | None = None

    @model_validator(mode="after")
    def validate_page(self) -> ConversationPage:
        conversation_ids = tuple(item.conversation_id for item in self.items)
        if any(item.tenant_id != self.tenant_id for item in self.items):
            raise ValueError("conversation page contains a cross-tenant record")
        if len(conversation_ids) != len(set(conversation_ids)):
            raise ValueError("conversation page contains duplicate conversations")
        if self.sort_by == ConversationSortField.UPDATED_AT:
            observed_updated_order = tuple(
                (item.updated_at, item.conversation_id) for item in self.items
            )
            expected_updated_order = tuple(
                sorted(
                    observed_updated_order,
                    reverse=self.sort_direction == ConversationSortDirection.DESC,
                )
            )
            ordered = observed_updated_order == expected_updated_order
        else:
            expected_id_order = tuple(
                sorted(
                    conversation_ids,
                    reverse=self.sort_direction == ConversationSortDirection.DESC,
                )
            )
            ordered = conversation_ids == expected_id_order
        if not ordered:
            raise ValueError("conversation page does not match its declared order")
        if self.next_cursor is not None:
            if not self.items:
                raise ValueError("an empty conversation page cannot carry a cursor")
            try:
                cursor = decode_conversation_cursor(self.next_cursor)
            except ValueError as exc:
                raise ValueError("conversation page carries an invalid cursor") from exc
            final = self.items[-1]
            if (
                cursor.tenant_id != self.tenant_id
                or cursor.sort_by != self.sort_by
                or cursor.sort_direction != self.sort_direction
                or cursor.conversation_id != final.conversation_id
                or cursor.updated_at
                != (
                    final.updated_at
                    if self.sort_by == ConversationSortField.UPDATED_AT
                    else None
                )
            ):
                raise ValueError("next cursor must identify the last returned conversation")
        return self


class ConversationMessage(ContractModel):
    message_id: OpaqueId
    sequence: Annotated[int, Field(ge=1)]
    direction: Annotated[str, StringConstraints(pattern=r"^(inbound|outbound|system)$")]
    text: MessageText
    language: LanguageCode
    created_at: UtcDateTime


class ReplyDeliveryStatus(StrEnum):
    """What the durable delivery path can truthfully prove for one parent run."""

    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"
    MISSING = "missing"


class ReplyDeliverySummary(ContractModel):
    """Receipt-backed delivery evidence, never an inference from composed text.

    A delivered outcome carries the exact stored outbound message and the
    completed StoreReply receipt that attests its conversation revision.  Every
    other state deliberately withholds message content so an incomplete or
    contradictory chain cannot be presented as user-visible delivery.
    """

    status: ReplyDeliveryStatus
    reason_code: ReasonCode
    child_run_id: OpaqueId | None = None
    receipt_id: OpaqueId | None = None
    message_id: OpaqueId | None = None
    message_sequence: Annotated[int, Field(ge=1)] | None = None
    text: MessageText | None = None
    language: LanguageCode | None = None
    delivered_at: UtcDateTime | None = None

    @model_validator(mode="after")
    def validate_proof_shape(self) -> ReplyDeliverySummary:
        message_proof = (
            self.message_id,
            self.message_sequence,
            self.text,
            self.language,
            self.delivered_at,
        )
        if self.status == ReplyDeliveryStatus.DELIVERED:
            if (
                self.child_run_id is None
                or self.receipt_id is None
                or any(item is None for item in message_proof)
            ):
                raise ValueError(
                    "delivered outcome requires its child, receipt, and stored message"
                )
            return self
        if any(item is not None for item in message_proof):
            raise ValueError("a non-delivered outcome cannot expose message content")
        if self.receipt_id is not None and self.child_run_id is None:
            raise ValueError("a delivery receipt requires its child run")
        return self


class RunSummary(ContractModel):
    """Enough to pick a run out of a list; the trace lives in the inspection.

    response_text is what the run composed, read back from its audit. It remains
    useful diagnostic material, but only delivery may claim that a reply reached
    the durable conversation transcript.
    """

    run_id: OpaqueId
    turn_id: OpaqueId
    status: RunStatus
    reason_code: ReasonCode
    action: ActionPipelineDisposition | None = None
    response_text: MessageText | None = None
    delivery: ReplyDeliverySummary
    created_at: UtcDateTime


class TurnSummary(ContractModel):
    """One sealed turn and the messages the assembler folded into it.

    Messages and turns are different things, and the difference is invisible in
    a transcript: two fragments a second apart look exactly like two fragments a
    minute apart. This is what makes the fold legible - it says which messages
    the assembler decided were one thing to answer, and why it stopped waiting.
    """

    turn_id: OpaqueId
    message_ids: Annotated[tuple[OpaqueId, ...], Field(min_length=1, max_length=10)]
    close_reason: TurnCloseReason
    closed_at: UtcDateTime
    run_id: OpaqueId | None = None
    dead_lettered: bool = False

    @model_validator(mode="after")
    def validate_turn(self) -> TurnSummary:
        if len(set(self.message_ids)) != len(self.message_ids):
            raise ValueError("a turn cannot fold the same message twice")
        if self.run_id is not None and self.dead_lettered:
            raise ValueError("a dead-lettered turn never launched a run")
        return self


class ConversationDetail(ContractModel):
    conversation: ConversationSummary
    messages: Annotated[tuple[ConversationMessage, ...], Field(max_length=50)] = ()
    turns: Annotated[tuple[TurnSummary, ...], Field(max_length=50)] = ()
    runs: Annotated[tuple[RunSummary, ...], Field(max_length=50)] = ()
    messages_has_more: bool
    turns_has_more: bool
    runs_has_more: bool

    @model_validator(mode="after")
    def validate_ordering(self) -> ConversationDetail:
        sequences = tuple(item.sequence for item in self.messages)
        if sequences != tuple(sorted(sequences)):
            raise ValueError("conversation messages must be ordered by sequence")
        if len(sequences) != len(set(sequences)):
            raise ValueError("conversation cannot repeat a message sequence")
        run_ids = tuple(item.run_id for item in self.runs)
        if len(run_ids) != len(set(run_ids)):
            raise ValueError("conversation cannot repeat a run")
        turn_ids = tuple(item.turn_id for item in self.turns)
        if len(turn_ids) != len(set(turn_ids)):
            raise ValueError("conversation cannot repeat a turn")
        folded = tuple(
            message_id for turn in self.turns for message_id in turn.message_ids
        )
        if len(folded) != len(set(folded)):
            raise ValueError("a message cannot belong to two turns")
        for section, items, has_more in (
            ("messages", self.messages, self.messages_has_more),
            ("turns", self.turns, self.turns_has_more),
            ("runs", self.runs, self.runs_has_more),
        ):
            if has_more and len(items) != 50:
                raise ValueError(
                    f"{section}_has_more requires the complete 50-item bounded window"
                )
        return self


class CommandSummary(ContractModel):
    command_id: OpaqueId
    action: ActionName
    status: OutboxEntryStatus
    attempt_count: Annotated[int, Field(ge=0)]
    idempotency_key: OpaqueId
    last_reason_code: ReasonCode | None = None


class ReceiptSummary(ContractModel):
    """Proof of what the mutation actually did to the authoritative revisions."""

    receipt_id: OpaqueId
    command_id: OpaqueId
    status: ReceiptStatus
    result_code: ReasonCode
    reconciliation_required: bool
    before_subject_revision: Annotated[int, Field(ge=0)]
    after_subject_revision: Annotated[int, Field(ge=0)]
    before_conversation_revision: Annotated[int, Field(ge=1)]
    after_conversation_revision: Annotated[int, Field(ge=1)]


class RunInspection(ContractModel):
    """One run, separated into the stages an operator has to be able to tell apart."""

    tenant_id: OpaqueId
    run_id: OpaqueId
    conversation_id: OpaqueId
    turn_id: OpaqueId
    status: RunStatus
    reason_code: ReasonCode
    created_at: UtcDateTime
    audit: RunAudit | None = None
    commands: Annotated[tuple[CommandSummary, ...], Field(max_length=8)] = ()
    receipts: Annotated[tuple[ReceiptSummary, ...], Field(max_length=8)] = ()

    @model_validator(mode="after")
    def validate_inspection(self) -> RunInspection:
        command_ids = {item.command_id for item in self.commands}
        if len(command_ids) != len(self.commands):
            raise ValueError("run inspection cannot repeat a command")
        if any(item.command_id not in command_ids for item in self.receipts):
            raise ValueError("a receipt must attest a command of this run")
        return self


class RunInspectionRepository(Protocol):
    @property
    def tenant_id(self) -> str: ...

    def list_conversations(
        self,
        *,
        spec: ConversationListSpec,
        cursor: ConversationListCursor | None,
        limit: int,
    ) -> ConversationPage: ...

    def get_conversation(self, *, conversation_id: str) -> ConversationDetail | None: ...

    def get_run(self, *, run_id: str) -> RunInspection | None: ...

    def run_was_launched(self, *, run_id: str) -> bool: ...


class RunInspectionServiceError(RuntimeError):
    """Base error exposed by the read-only inspection boundary."""


class RunInspectionRejected(RunInspectionServiceError):
    """The caller supplied an invalid identifier or page boundary."""


class RunInspectionMissing(RunInspectionServiceError):
    """The conversation or run does not exist in this tenant."""


class RunInspectionLost(RunInspectionMissing):
    """A sealed turn names this run, but no run record was ever written for it.

    Runs launched before the model-call ledger moved out of the runs collection
    could lose their record: the ledger claimed the unique (tenant_id, turn_id)
    slot first, the record's insert came back as a duplicate key, and record_run
    read that as a redelivery and dropped it. The migration moved the ledgers out;
    it cannot recreate a record that was never written.

    This is a subclass of RunInspectionMissing so a caller that only knows the
    general case still behaves correctly. It exists so the operator reading the
    inspector is told the difference between "no such run" and "this run ran, and
    its trace is gone".
    """


class RunInspectionUnavailable(RunInspectionServiceError):
    """The tenant-scoped repository cannot safely serve this request."""


class RunInspectionService(Protocol):
    def list_conversations(
        self,
        *,
        tenant_id: str,
        spec: ConversationListSpec,
        cursor: str | None,
        limit: int,
    ) -> ConversationPage: ...

    def get_conversation(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> ConversationDetail: ...

    def get_run(self, *, tenant_id: str, run_id: str) -> RunInspection: ...


RunInspectionRepositoryFactory = Callable[[str], RunInspectionRepository]


class RunInspectionApplicationService:
    """Read one tenant's conversations and runs without accepting client scope."""

    def __init__(self, *, repository_factory: RunInspectionRepositoryFactory) -> None:
        self._repository_factory = repository_factory

    def list_conversations(
        self,
        *,
        tenant_id: str,
        spec: ConversationListSpec,
        cursor: str | None,
        limit: int,
    ) -> ConversationPage:
        if not isinstance(spec, ConversationListSpec):
            raise RunInspectionRejected("conversation listing spec was rejected")
        decoded_cursor = None
        if cursor is not None:
            try:
                decoded_cursor = decode_conversation_cursor(cursor)
            except ValueError as exc:
                raise RunInspectionRejected("conversation cursor was rejected") from exc
            if (
                decoded_cursor.tenant_id != tenant_id
                or decoded_cursor.query_fingerprint != spec.canonical_fingerprint()
                or decoded_cursor.sort_by != spec.sort_by
                or decoded_cursor.sort_direction != spec.sort_direction
            ):
                raise RunInspectionRejected(
                    "conversation cursor does not belong to this tenant and query"
                )
        with _translated_failures("conversation listing"):
            page = self._scoped(tenant_id).list_conversations(
                spec=spec,
                cursor=decoded_cursor,
                limit=limit,
            )
            if (
                not isinstance(page, ConversationPage)
                or page.tenant_id != tenant_id
                or page.sort_by != spec.sort_by
                or page.sort_direction != spec.sort_direction
            ):
                raise RunInspectionUnavailable(
                    "inspection repository returned a contradictory page scope"
                )
            if page.next_cursor is not None:
                try:
                    next_cursor = decode_conversation_cursor(page.next_cursor)
                except ValueError as exc:
                    raise RunInspectionUnavailable(
                        "inspection repository returned an invalid page cursor"
                    ) from exc
                if next_cursor.query_fingerprint != spec.canonical_fingerprint():
                    raise RunInspectionUnavailable(
                        "inspection repository returned another query's cursor"
                    )
            return page

    def get_conversation(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> ConversationDetail:
        with _translated_failures("conversation detail"):
            detail = self._scoped(tenant_id).get_conversation(
                conversation_id=conversation_id
            )
            if detail is None:
                raise RunInspectionMissing("conversation does not exist")
            if detail.conversation.tenant_id != tenant_id:
                raise RunInspectionUnavailable(
                    "inspection repository returned another tenant's conversation"
                )
            return detail

    def get_run(self, *, tenant_id: str, run_id: str) -> RunInspection:
        with _translated_failures("run inspection"):
            repository = self._scoped(tenant_id)
            inspection = repository.get_run(run_id=run_id)
            if inspection is None:
                if repository.run_was_launched(run_id=run_id):
                    raise RunInspectionLost("run record was never written")
                raise RunInspectionMissing("run does not exist")
            if inspection.tenant_id != tenant_id:
                raise RunInspectionUnavailable(
                    "inspection repository returned another tenant's run"
                )
            return inspection

    def _scoped(self, tenant_id: str) -> RunInspectionRepository:
        repository = self._repository_factory(tenant_id)
        if repository.tenant_id != tenant_id:
            raise RunInspectionUnavailable(
                "inspection repository tenant scope does not match"
            )
        return repository


@contextmanager
def _translated_failures(operation: str) -> Iterator[None]:
    """Keep provider and storage detail out of the admin boundary."""

    try:
        yield
    except RunInspectionServiceError:
        raise
    except InvalidLookupKey as exc:
        raise RunInspectionRejected(f"{operation} input was rejected") from exc
    except (IdentityRepositoryError, RunPersistenceError) as exc:
        raise RunInspectionUnavailable(f"{operation} is unavailable") from exc
