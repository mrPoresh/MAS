from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
from intent_platform.domain.enums import (
    ActionName,
    ReceiptStatus,
    RunStatus,
    TurnCloseReason,
)
from intent_platform.storage.errors import IdentityRepositoryError, InvalidLookupKey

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
    """Enough to pick a run out of a list; the trace lives in the inspection.

    response_text is what the run composed, read back from its audit. It is not
    proof that anything was delivered: nothing proposes store_reply today, so a
    composed answer reaches a screen and stops there. Presenting it as a sent
    message would be the one lie this projection must not tell.
    """

    run_id: OpaqueId
    turn_id: OpaqueId
    status: RunStatus
    reason_code: ReasonCode
    action: ActionPipelineDisposition | None = None
    response_text: MessageText | None = None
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
        after_conversation_id: str | None,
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
        after_conversation_id: str | None,
        limit: int,
    ) -> ConversationPage:
        with _translated_failures("conversation listing"):
            page = self._scoped(tenant_id).list_conversations(
                after_conversation_id=after_conversation_id,
                limit=limit,
            )
            if not isinstance(page, ConversationPage) or page.tenant_id != tenant_id:
                raise RunInspectionUnavailable(
                    "inspection repository returned a contradictory page scope"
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
    except IdentityRepositoryError as exc:
        raise RunInspectionUnavailable(f"{operation} is unavailable") from exc
    except Exception as exc:
        if _is_provider_failure(exc):
            raise RunInspectionUnavailable(f"{operation} is unavailable") from exc
        raise


def _is_provider_failure(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    try:
        from pymongo.errors import PyMongoError
    except (ImportError, ModuleNotFoundError):
        return False
    return isinstance(exc, PyMongoError)
