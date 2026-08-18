from __future__ import annotations

from typing import Annotated, Protocol

from pydantic import Field, StringConstraints, model_validator

from intent_platform.application.action_pipeline import ActionPipelineDisposition
from intent_platform.application.outbox import OutboxEntryStatus
from intent_platform.application.run_audit import RunAudit
from intent_platform.domain.base import (
    ContractModel,
    OpaqueId,
    ReasonCode,
    UtcDateTime,
)
from intent_platform.domain.enums import ActionName, ReceiptStatus, RunStatus

LanguageCode = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")]
MessageText = Annotated[str, StringConstraints(min_length=1, max_length=12_000)]


class ConversationSummary(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    user_id: OpaqueId
    preferred_language: LanguageCode
    revision: Annotated[int, Field(ge=1)]
    last_message_sequence: Annotated[int, Field(ge=0)]
    requires_operator: bool
    created_at: UtcDateTime
    updated_at: UtcDateTime


class ConversationPage(ContractModel):
    """One stable, tenant-scoped keyset page of conversations."""

    tenant_id: OpaqueId
    items: tuple[ConversationSummary, ...]
    next_after_conversation_id: OpaqueId | None = None

    @model_validator(mode="after")
    def validate_page(self) -> ConversationPage:
        conversation_ids = tuple(item.conversation_id for item in self.items)
        if any(item.tenant_id != self.tenant_id for item in self.items):
            raise ValueError("conversation page contains a cross-tenant record")
        if len(conversation_ids) != len(set(conversation_ids)):
            raise ValueError("conversation page contains duplicate conversations")
        if conversation_ids != tuple(sorted(conversation_ids)):
            raise ValueError("conversation page must be ordered by conversation_id")
        if self.next_after_conversation_id is not None and (
            not self.items
            or self.next_after_conversation_id != self.items[-1].conversation_id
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


class RunSummary(ContractModel):
    """Enough to pick a run out of a list; the trace lives in the inspection."""

    run_id: OpaqueId
    turn_id: OpaqueId
    status: RunStatus
    reason_code: ReasonCode
    action: ActionPipelineDisposition | None = None
    created_at: UtcDateTime


class ConversationDetail(ContractModel):
    conversation: ConversationSummary
    messages: Annotated[tuple[ConversationMessage, ...], Field(max_length=50)] = ()
    runs: Annotated[tuple[RunSummary, ...], Field(max_length=50)] = ()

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
        after_conversation_id: str | None,
        limit: int,
    ) -> ConversationPage: ...

    def get_conversation(self, *, conversation_id: str) -> ConversationDetail | None: ...

    def get_run(self, *, run_id: str) -> RunInspection | None: ...


class RunInspectionServiceError(RuntimeError):
    """Base error exposed by the read-only inspection boundary."""


class RunInspectionRejected(RunInspectionServiceError):
    """The caller supplied an invalid identifier or page boundary."""


class RunInspectionMissing(RunInspectionServiceError):
    """The conversation or run does not exist in this tenant."""


class RunInspectionUnavailable(RunInspectionServiceError):
    """The tenant-scoped repository cannot safely serve this request."""
