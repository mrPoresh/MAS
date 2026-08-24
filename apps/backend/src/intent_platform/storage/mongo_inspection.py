from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import wraps
from itertools import islice
from typing import Any, Protocol

from pydantic import ValidationError

from intent_platform.application.action_executors import reply_content_fingerprint
from intent_platform.application.run_inspection import (
    CommandSummary,
    ConversationDetail,
    ConversationMessage,
    ConversationPage,
    ConversationSummary,
    ReceiptSummary,
    ReplyDeliveryStatus,
    ReplyDeliverySummary,
    RunInspection,
    RunSummary,
    TurnSummary,
)
from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.decisions import StoreReplyArgs
from intent_platform.domain.delivery import expected_delivery_child_run_id
from intent_platform.domain.enums import ActionName, ReceiptStatus, RunStatus
from intent_platform.storage.business_codec import (
    conversation_from_document,
    message_from_document,
)
from intent_platform.storage.business_models import BusinessMessageRecord, MessageDirection
from intent_platform.storage.errors import (
    IdentityRepositoryError,
    InvalidLookupKey,
    RepositoryContractError,
)
from intent_platform.storage.outbox_codec import (
    outbox_entry_from_document,
    receipt_record_from_document,
)
from intent_platform.storage.run_codec import (
    run_record_from_document,
    sealed_turn_from_document,
)
from intent_platform.storage.run_models import MalformedRunStorage, RunRecord
from intent_platform.storage.tenant import (
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_CONVERSATIONS = "conversations"
_MESSAGES = "messages"
_RUNS = "runs"
_SNAPSHOTS = "turn_snapshots"
_COMMANDS = "action_commands"
_RECEIPTS = "execution_receipts"

_MAX_MESSAGES = 50
_MAX_RUNS = 50
_MAX_TURNS = 50
_MAX_COMMANDS = 8

class _Collection(Protocol):
    def find_one(self, query: Mapping[str, Any]) -> dict[str, Any] | None: ...

    def find(self, query: Mapping[str, Any], **kwargs: object) -> Any: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


def _translate_provider_failures[**P, T](
    method: Callable[P, T],
) -> Callable[P, T]:
    """Keep PyMongo and transport types behind the repository adapter."""

    @wraps(method)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return method(*args, **kwargs)
        except IdentityRepositoryError:
            raise
        except Exception as exc:
            if _is_provider_failure(exc):
                raise IdentityRepositoryError(
                    "run inspection storage is unavailable"
                ) from exc
            raise

    return wrapped


def _is_provider_failure(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    try:
        from pymongo.errors import PyMongoError
    except (ImportError, ModuleNotFoundError):
        return False
    return isinstance(exc, PyMongoError)


class MongoRunInspectionRepository:
    """Read-only, tenant-scoped assembly of what one run actually did.

    Nothing here re-derives a decision. Every stage is read from the record the
    run wrote at the time, so the inspector shows history rather than a fresh
    opinion about history.
    """

    def __init__(self, database: _Database, *, tenant_id: str) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @_translate_provider_failures
    def list_conversations(
        self,
        *,
        after_conversation_id: str | None,
        limit: int,
    ) -> ConversationPage:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise InvalidLookupKey("limit")
        query = tenant_filter(self._tenant_id)
        if after_conversation_id is not None:
            safe_cursor = require_opaque_lookup_id(
                after_conversation_id,
                field_name="after_conversation_id",
            )
            # The caller supplies only a validated scalar. The adapter owns the
            # Mongo operator and retains the mandatory tenant fence.
            query["conversation_id"] = {"$gt": safe_cursor}

        documents = list(
            islice(
                self._database[_CONVERSATIONS].find(
                    query,
                    sort=[("conversation_id", 1)],
                    limit=limit + 1,
                ),
                limit + 1,
            )
        )
        summaries = tuple(self._conversation(document) for document in documents)
        has_more = len(summaries) > limit
        items = summaries[:limit]
        return ConversationPage(
            tenant_id=self._tenant_id,
            items=items,
            next_after_conversation_id=items[-1].conversation_id if has_more else None,
        )

    @_translate_provider_failures
    def get_conversation(self, *, conversation_id: str) -> ConversationDetail | None:
        safe_conversation_id = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        document = self._database[_CONVERSATIONS].find_one(
            tenant_filter(self._tenant_id, {"conversation_id": safe_conversation_id})
        )
        if document is None:
            return None
        return ConversationDetail(
            conversation=self._conversation(document),
            messages=self._messages(safe_conversation_id),
            turns=self._turns(safe_conversation_id),
            runs=self._runs(safe_conversation_id),
        )

    @_translate_provider_failures
    def get_run(self, *, run_id: str) -> RunInspection | None:
        safe_run_id = require_opaque_lookup_id(run_id, field_name="run_id")
        document = self._database[_RUNS].find_one(
            tenant_filter(self._tenant_id, {"run_id": safe_run_id})
        )
        if document is None:
            return None
        record = self._run_record(document)
        commands = self._commands(safe_run_id)
        known = {item.command_id for item in commands}
        return RunInspection(
            tenant_id=self._tenant_id,
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            turn_id=record.turn_id,
            status=record.fence.status,
            reason_code=record.reason_code,
            created_at=record.created_at,
            audit=record.audit,
            commands=commands,
            receipts=self._receipts(safe_run_id, known),
        )

    @_translate_provider_failures
    def run_was_launched(self, *, run_id: str) -> bool:
        """Whether a sealed turn claims this run, whatever the runs collection holds.

        The turn is the only other place a run_id is written, and it is written
        by the same tick that records the run. A turn naming a run that has no
        record is therefore evidence the record was lost, not that the caller
        invented an identifier.
        """

        safe_run_id = require_opaque_lookup_id(run_id, field_name="run_id")
        document = self._database[_SNAPSHOTS].find_one(
            tenant_filter(self._tenant_id, {"run_id": safe_run_id})
        )
        return document is not None

    def _messages(self, conversation_id: str) -> tuple[ConversationMessage, ...]:
        documents = list(
            islice(
                self._database[_MESSAGES].find(
                    tenant_filter(self._tenant_id, {"conversation_id": conversation_id}),
                    sort=[("sequence", 1)],
                    limit=_MAX_MESSAGES,
                ),
                _MAX_MESSAGES,
            )
        )
        try:
            records = tuple(message_from_document(item) for item in documents)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored conversation message is invalid") from exc
        for record in records:
            if record.tenant_id != self._tenant_id:
                raise RepositoryContractError("stored message crossed tenant scope")
        return tuple(
            ConversationMessage(
                message_id=record.message_id,
                sequence=record.sequence,
                direction=record.direction.value,
                text=record.text,
                language=record.language,
                created_at=record.created_at,
            )
            for record in records
        )

    def _turns(self, conversation_id: str) -> tuple[TurnSummary, ...]:
        """Read the assembler's own record of which messages became one turn.

        The fold is not re-derived from timestamps here. Whether two fragments
        were one turn was decided once, under a lease, by the assembly worker;
        reading its answer is the only way to show what actually happened rather
        than what replaying the clock today would decide.
        """

        documents = list(
            islice(
                self._database[_SNAPSHOTS].find(
                    tenant_filter(self._tenant_id, {"conversation_id": conversation_id}),
                    sort=[("closed_at", 1), ("turn_id", 1)],
                    limit=_MAX_TURNS,
                ),
                _MAX_TURNS,
            )
        )
        try:
            records = tuple(sealed_turn_from_document(item) for item in documents)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored sealed turn is invalid") from exc
        for record in records:
            if record.tenant_id != self._tenant_id:
                raise RepositoryContractError("stored sealed turn crossed tenant scope")
        return tuple(
            TurnSummary(
                turn_id=record.turn_id,
                message_ids=record.snapshot.message_ids,
                close_reason=record.snapshot.close_reason,
                closed_at=record.snapshot.closed_at,
                run_id=record.run_id,
                dead_lettered=record.dead_lettered_at is not None,
            )
            for record in records
        )

    def _runs(self, conversation_id: str) -> tuple[RunSummary, ...]:
        documents = list(
            islice(
                self._database[_RUNS].find(
                    tenant_filter(self._tenant_id, {"conversation_id": conversation_id}),
                    sort=[("created_at", -1), ("run_id", 1)],
                    limit=_MAX_RUNS,
                ),
                _MAX_RUNS,
            )
        )
        records = tuple(self._run_record(document) for document in documents)
        children = self._delivery_children(records)
        messages = self._delivery_messages(children)
        summaries: list[RunSummary] = []
        for record in records:
            child = children.get(record.run_id)
            summaries.append(
                RunSummary(
                    run_id=record.run_id,
                    turn_id=record.turn_id,
                    status=record.fence.status,
                    reason_code=record.reason_code,
                    action=record.audit.disposition if record.audit is not None else None,
                    response_text=(
                        record.audit.response_text if record.audit is not None else None
                    ),
                    delivery=self._delivery_summary(
                        record,
                        child=child,
                        message=(messages.get(child.run_id) if child is not None else None),
                    ),
                    created_at=record.created_at,
                )
            )
        return tuple(summaries)

    def _delivery_children(
        self,
        records: tuple[RunRecord, ...],
    ) -> dict[str, RunRecord]:
        """Load every deterministic delivery child in one tenant-scoped read."""

        parents_by_child_id: dict[str, RunRecord] = {}
        for parent in records:
            command = parent.command
            receipt = parent.receipt
            if (
                command is None
                or command.action == ActionName.STORE_REPLY
                or receipt is None
                or receipt.status != ReceiptStatus.COMPLETED
            ):
                continue
            child_run_id = expected_delivery_child_run_id(
                tenant_id=self._tenant_id,
                parent_run_id=parent.run_id,
                parent_turn_id=parent.turn_id,
                parent_command_ref=command.to_ref(),
                source_receipt_ref=receipt.to_ref(),
            )
            if child_run_id in parents_by_child_id:
                raise RepositoryContractError(
                    "two parent runs resolved to the same delivery child"
                )
            parents_by_child_id[child_run_id] = parent
        if not parents_by_child_id:
            return {}

        documents = list(
            islice(
                self._database[_RUNS].find(
                    tenant_filter(
                        self._tenant_id,
                        {"run_id": {"$in": tuple(parents_by_child_id)}},
                    ),
                    limit=len(parents_by_child_id),
                ),
                len(parents_by_child_id),
            )
        )
        children: dict[str, RunRecord] = {}
        seen_child_ids: set[str] = set()
        for document in documents:
            child = self._run_record(document)
            matched_parent = parents_by_child_id.get(child.run_id)
            if matched_parent is None or child.run_id in seen_child_ids:
                raise RepositoryContractError(
                    "delivery child batch returned an unexpected run"
                )
            self._validate_delivery_child(matched_parent, child)
            children[matched_parent.run_id] = child
            seen_child_ids.add(child.run_id)
        return children

    def _validate_delivery_child(self, parent: RunRecord, child: RunRecord) -> None:
        command = parent.command
        receipt = parent.receipt
        if command is None or receipt is None:
            raise RepositoryContractError("delivery child has no completed parent chain")
        prepared = child.prepared_delivery
        if (
            prepared is None
            or prepared.parent_context != parent.context
            or prepared.lineage.parent_run_id != parent.run_id
            or prepared.lineage.parent_command_ref != command.to_ref()
            or prepared.source_command != command
            or prepared.source_receipt != receipt
            or prepared.reply_plan != parent.reply_plan
            or child.conversation_id != parent.conversation_id
        ):
            raise RepositoryContractError(
                "stored delivery child contradicts its exact parent run"
            )

    def _delivery_messages(
        self,
        children: Mapping[str, RunRecord],
    ) -> dict[str, BusinessMessageRecord]:
        """Load exact completed StoreReply messages in one tenant-scoped read."""

        children_by_message_id: dict[str, RunRecord] = {}
        for child in children.values():
            command = child.command
            receipt = child.receipt
            if (
                command is None
                or command.action != ActionName.STORE_REPLY
                or receipt is None
                or receipt.status != ReceiptStatus.COMPLETED
            ):
                continue
            message_id = "message-reply-" + fingerprint_text(
                "\x1f".join((self._tenant_id, command.idempotency_key))
            )
            if message_id in children_by_message_id:
                raise RepositoryContractError(
                    "two delivery children resolved to the same stored message"
                )
            children_by_message_id[message_id] = child
        if not children_by_message_id:
            return {}

        documents = list(
            islice(
                self._database[_MESSAGES].find(
                    tenant_filter(
                        self._tenant_id,
                        {"message_id": {"$in": tuple(children_by_message_id)}},
                    ),
                    limit=len(children_by_message_id),
                ),
                len(children_by_message_id),
            )
        )
        messages: dict[str, BusinessMessageRecord] = {}
        seen_message_ids: set[str] = set()
        for document in documents:
            try:
                message = message_from_document(document)
            except (ValidationError, TypeError, ValueError) as exc:
                raise MalformedRunStorage("stored delivery message is invalid") from exc
            matched_child = children_by_message_id.get(message.message_id)
            if matched_child is None or message.message_id in seen_message_ids:
                raise RepositoryContractError(
                    "delivery message batch returned an unexpected message"
                )
            if self._message_matches_delivery(matched_child, message):
                messages[matched_child.run_id] = message
            seen_message_ids.add(message.message_id)
        return messages

    def _delivery_summary(
        self,
        record: RunRecord,
        *,
        child: RunRecord | None,
        message: BusinessMessageRecord | None,
    ) -> ReplyDeliverySummary:
        """Project delivery only from the persisted child receipt and message.

        The audit response is intentionally absent from this calculation.  A
        model can compose text without delivery; only the StoreReply child can
        bridge that text into the authoritative conversation transcript.
        """

        command = record.command
        if command is not None and command.action == ActionName.STORE_REPLY:
            return ReplyDeliverySummary(
                status=ReplyDeliveryStatus.MISSING,
                reason_code="delivery_child_is_not_a_parent_reply",
            )
        if child is None:
            if command is None:
                return ReplyDeliverySummary(
                    status=ReplyDeliveryStatus.MISSING,
                    reason_code=(
                        "receipt_backed_delivery_not_requested"
                        if record.audit is not None
                        and record.audit.response_text is not None
                        else "reply_not_composed"
                    ),
                )
            receipt = record.receipt
            if receipt is not None:
                if receipt.status == ReceiptStatus.COMPLETED:
                    # Parent completion and child creation share one transaction.
                    # Missing the child is incomplete proof, never delivery.
                    return ReplyDeliverySummary(
                        status=ReplyDeliveryStatus.MISSING,
                        reason_code="delivery_child_missing",
                    )
                if receipt.status == ReceiptStatus.AMBIGUOUS:
                    return ReplyDeliverySummary(
                        status=ReplyDeliveryStatus.PENDING,
                        reason_code=receipt.result_code,
                    )
                return ReplyDeliverySummary(
                    status=ReplyDeliveryStatus.FAILED,
                    reason_code=receipt.result_code,
                )
            if record.fence.status in {
                RunStatus.FAILED,
                RunStatus.CANCELLED,
                RunStatus.DEAD_LETTERED,
            }:
                return ReplyDeliverySummary(
                    status=ReplyDeliveryStatus.FAILED,
                    reason_code=record.reason_code,
                )
            return ReplyDeliverySummary(
                status=ReplyDeliveryStatus.PENDING,
                reason_code=record.reason_code,
            )

        receipt = child.receipt
        if receipt is None:
            if child.fence.status in {
                RunStatus.FAILED,
                RunStatus.CANCELLED,
                RunStatus.DEAD_LETTERED,
            }:
                status = ReplyDeliveryStatus.FAILED
            else:
                status = ReplyDeliveryStatus.PENDING
            return ReplyDeliverySummary(
                status=status,
                reason_code=child.reason_code,
                child_run_id=child.run_id,
            )
        if receipt.status == ReceiptStatus.AMBIGUOUS:
            return ReplyDeliverySummary(
                status=ReplyDeliveryStatus.PENDING,
                reason_code=receipt.result_code,
                child_run_id=child.run_id,
                receipt_id=receipt.receipt_id,
            )
        if receipt.status != ReceiptStatus.COMPLETED:
            return ReplyDeliverySummary(
                status=ReplyDeliveryStatus.FAILED,
                reason_code=receipt.result_code,
                child_run_id=child.run_id,
                receipt_id=receipt.receipt_id,
            )

        if message is None:
            return ReplyDeliverySummary(
                status=ReplyDeliveryStatus.MISSING,
                reason_code="delivery_message_proof_missing",
                child_run_id=child.run_id,
                receipt_id=receipt.receipt_id,
            )
        return ReplyDeliverySummary(
            status=ReplyDeliveryStatus.DELIVERED,
            reason_code=receipt.result_code,
            child_run_id=child.run_id,
            receipt_id=receipt.receipt_id,
            message_id=message.message_id,
            message_sequence=message.sequence,
            text=message.text,
            language=message.language,
            delivered_at=message.created_at,
        )

    def _message_matches_delivery(
        self,
        child: RunRecord,
        message: BusinessMessageRecord,
    ) -> bool:
        command = child.command
        receipt = child.receipt
        if command is None or receipt is None or command.action != ActionName.STORE_REPLY:
            return False
        arguments = command.arguments
        if not isinstance(arguments, StoreReplyArgs):
            return False
        provenance = message.delivery_provenance
        expected_fingerprint = reply_content_fingerprint(
            language=arguments.language,
            text=arguments.text,
            command_fingerprint=command.canonical_fingerprint(),
            deadline_at=command.deadline_at,
        )
        return not (
            arguments.tenant_id != self._tenant_id
            or arguments.conversation_id != child.conversation_id
            or message.tenant_id != self._tenant_id
            or message.conversation_id != child.conversation_id
            or message.user_id != child.context.subject_id
            or message.direction != MessageDirection.OUTBOUND
            or message.text != arguments.text
            or message.language != arguments.language
            or message.created_at != receipt.meta.created_at
            or provenance is None
            or provenance.idempotency_key != command.idempotency_key
            or provenance.content_fingerprint != expected_fingerprint
            or provenance.minimum_conversation_revision
            != command.revision_fence.expected_conversation_revision
            or provenance.before_conversation_revision
            != receipt.before_conversation_revision
            or provenance.after_conversation_revision
            != receipt.after_conversation_revision
        )

    def _commands(self, run_id: str) -> tuple[CommandSummary, ...]:
        documents = list(
            islice(
                self._database[_COMMANDS].find(
                    tenant_filter(self._tenant_id, {"run_id": run_id}),
                    sort=[("command_id", 1)],
                    limit=_MAX_COMMANDS,
                ),
                _MAX_COMMANDS,
            )
        )
        try:
            entries = tuple(outbox_entry_from_document(item) for item in documents)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored action command is invalid") from exc
        for entry in entries:
            if entry.tenant_id != self._tenant_id:
                raise RepositoryContractError("stored command crossed tenant scope")
        return tuple(
            CommandSummary(
                command_id=entry.command_id,
                action=entry.command.action,
                status=entry.status,
                attempt_count=entry.attempt_count,
                idempotency_key=entry.idempotency_key,
                last_reason_code=entry.last_reason_code,
            )
            for entry in entries
        )

    def _receipts(
        self,
        run_id: str,
        known_command_ids: set[str],
    ) -> tuple[ReceiptSummary, ...]:
        documents = list(
            islice(
                self._database[_RECEIPTS].find(
                    tenant_filter(self._tenant_id, {"run_id": run_id}),
                    sort=[("receipt_id", 1)],
                    limit=_MAX_COMMANDS,
                ),
                _MAX_COMMANDS,
            )
        )
        try:
            records = tuple(receipt_record_from_document(item) for item in documents)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored execution receipt is invalid") from exc
        summaries: list[ReceiptSummary] = []
        for record in records:
            if record.tenant_id != self._tenant_id:
                raise RepositoryContractError("stored receipt crossed tenant scope")
            if record.command_id not in known_command_ids:
                # A receipt without its command would let the inspector imply a
                # mutation this run never commanded.
                raise RepositoryContractError("stored receipt attests an unknown command")
            summaries.append(
                ReceiptSummary(
                    receipt_id=record.receipt_id,
                    command_id=record.command_id,
                    status=record.receipt.status,
                    result_code=record.receipt.result_code,
                    reconciliation_required=record.receipt.reconciliation_required,
                    before_subject_revision=record.receipt.before_subject_revision,
                    after_subject_revision=record.receipt.after_subject_revision,
                    before_conversation_revision=record.receipt.before_conversation_revision,
                    after_conversation_revision=record.receipt.after_conversation_revision,
                )
            )
        return tuple(summaries)

    def _conversation(self, document: Mapping[str, Any]) -> ConversationSummary:
        try:
            record = conversation_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored conversation is invalid") from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored conversation crossed tenant scope")
        return ConversationSummary(
            tenant_id=record.tenant_id,
            conversation_id=record.conversation_id,
            user_id=record.user_id,
            preferred_language=record.preferred_language,
            revision=record.revision,
            last_message_sequence=record.last_message_sequence,
            requires_operator=record.requires_operator,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )

    def _run_record(self, document: Mapping[str, Any]) -> RunRecord:
        if "budget_schema_version" in document:
            # Not a damaged run record - not a run record at all. Older
            # databases kept model-call ledgers in this collection, where they
            # displaced the records they share a unique index with. Saying so
            # here is the difference between a five-minute fix and an hour spent
            # reading a decoder that was working correctly.
            raise MalformedRunStorage(
                "a model-call ledger is stored among runs; move it with "
                "scripts/mongo-migrate-run-budgets.ps1"
            )
        try:
            record = run_record_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored run record is invalid") from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored run crossed tenant scope")
        return record
