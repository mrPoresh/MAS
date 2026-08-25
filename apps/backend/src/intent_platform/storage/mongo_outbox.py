from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import Any, Protocol, TypeVar

from pydantic import ValidationError

from intent_platform.application.outbox import (
    OutboxCompletionProjectionError,
    OutboxEntryStatus,
    OutboxRetryableError,
)
from intent_platform.application.reply_delivery import (
    DeliveryProjectionNotReadyError,
    PreparedDeliveryRun,
    prepare_receipt_backed_delivery,
)
from intent_platform.application.run_receipt_outcomes import (
    dead_letter_run,
    mark_run_executing,
    settle_run_from_receipt,
)
from intent_platform.domain.enums import ActionName, ReceiptStatus
from intent_platform.domain.execution import ExecutionReceipt
from intent_platform.observability import current_trace
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.outbox_codec import (
    outbox_document_payload,
    outbox_entry_from_document,
    receipt_document_payload,
    receipt_record_from_document,
)
from intent_platform.storage.outbox_models import (
    ActionOutboxEntry,
    ExecutionReceiptRecord,
    MalformedOutboxStorage,
    OutboxLeaseConflict,
    OutboxReceiptConflict,
)
from intent_platform.storage.run_codec import (
    delivery_mirror_is_bson_stable,
    is_bson_projection_of,
    run_document_payload,
    run_record_from_document,
)
from intent_platform.storage.run_models import RunRecord
from intent_platform.storage.tenant import (
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_COMMANDS = "action_commands"
_CONVERSATIONS = "conversations"
_RECEIPTS = "execution_receipts"
_RUNS = "runs"
_LEGACY_RECONCILIATION_REASON = "legacy_command_requires_reconciliation"
_MALFORMED_RECONCILIATION_REASON = "malformed_command_requires_reconciliation"

_T = TypeVar("_T")


def _ceil_to_bson_millisecond(value: datetime) -> datetime:
    remainder = value.microsecond % 1_000
    if remainder == 0:
        return value
    return value + timedelta(microseconds=1_000 - remainder)


class _Collection(Protocol):
    def find_one(
        self,
        query: Mapping[str, Any],
        *,
        session: object | None = ...,
    ) -> dict[str, Any] | None: ...

    def insert_one(
        self,
        document: Mapping[str, Any],
        *,
        session: object | None = ...,
    ) -> object: ...

    def find_one_and_update(
        self,
        query: Mapping[str, Any],
        update: Mapping[str, Any],
        *,
        sort: list[tuple[str, int]] | None = ...,
        return_document: bool = ...,
        session: object | None = ...,
    ) -> dict[str, Any] | None: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class _Session(AbstractContextManager["_Session"], Protocol):
    def start_transaction(self) -> AbstractContextManager[object]: ...


class _Client(Protocol):
    def start_session(self) -> _Session: ...


class MongoActionOutboxRepository:
    """Tenant-scoped durable outbox; the command row carries its own dispatch lease."""

    def __init__(
        self,
        database: _Database,
        client: _Client,
        *,
        tenant_id: str,
    ) -> None:
        if client is None:
            raise TypeError("Mongo outbox requires a transaction-capable client")
        self._database = database
        self._client = client
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def _run_transaction(self, operation: Callable[[object], _T]) -> _T:
        try:
            with self._client.start_session() as session, session.start_transaction():
                return operation(session)
        except Exception as exc:
            if isinstance(exc, OutboxRetryableError):
                raise
            if _is_retryable_transaction_error(exc):
                raise OutboxRetryableError(
                    "Mongo outbox transaction must be retried as one operation"
                ) from exc
            raise

    def claim_due_command(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> ActionOutboxEntry | None:
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        expiry = _require_aware_datetime(lease_until, field_name="lease_until")
        if expiry <= observed_at:
            raise ValueError("lease_until must be after now")
        return self._run_transaction(
            lambda session: self._claim_with_run(
                worker_id=safe_worker_id,
                observed_at=observed_at,
                lease_until=expiry,
                session=session,
            )
        )

    def _claim_with_run(
        self,
        *,
        worker_id: str,
        observed_at: datetime,
        lease_until: datetime,
        session: object,
    ) -> ActionOutboxEntry | None:
        entry = self._claim_entry(
            worker_id=worker_id,
            observed_at=observed_at,
            lease_until=lease_until,
            session=session,
        )
        if entry is None:
            return None
        try:
            run = self._load_run(entry.run_id, session=session)
        except MalformedOutboxStorage:
            self._quarantine_claimed_entry(
                entry,
                worker_id=worker_id,
                observed_at=observed_at,
                session=session,
            )
            return None
        reconciled = self._entry_with_exact_run_command(entry, run)
        if run is None or run.schema_version == "1.0" or reconciled is None:
            # Version-1 action commits did not persist their command bundle.  The
            # run stays immutable and inspectable; only its orphan command is
            # terminally quarantined so it cannot poison the dispatcher loop.
            self._quarantine_claimed_entry(
                entry,
                worker_id=worker_id,
                observed_at=observed_at,
                session=session,
            )
            return None
        entry = reconciled
        executing = mark_run_executing(run.fence, entry.command)
        if executing != run.fence:
            self._persist_run(
                run.model_copy(update={"fence": executing}),
                expected=run,
                session=session,
            )
        return entry

    def _quarantine_claimed_entry(
        self,
        entry: ActionOutboxEntry,
        *,
        worker_id: str,
        observed_at: datetime,
        session: object,
    ) -> None:
        quarantined = self._database[_COMMANDS].find_one_and_update(
            self._leased_filter(entry.command_id, worker_id, observed_at),
            {
                "$set": {
                    "status": OutboxEntryStatus.DEAD_LETTER.value,
                    "last_reason_code": _LEGACY_RECONCILIATION_REASON,
                    "updated_at": observed_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
            session=session,
        )
        if quarantined is None:
            raise OutboxLeaseConflict(self._tenant_id, entry.command_id)
        decoded = self._decode(quarantined)
        if decoded.status != OutboxEntryStatus.DEAD_LETTER:
            raise MalformedOutboxStorage("legacy command quarantine was not terminal")

    def _claim_entry(
        self,
        *,
        worker_id: str,
        observed_at: datetime,
        lease_until: datetime,
        session: object | None,
    ) -> ActionOutboxEntry | None:
        document = self._database[_COMMANDS].find_one_and_update(
            {
                "tenant_id": self._tenant_id,
                "available_at": {"$lte": observed_at},
                "$or": [
                    {"status": OutboxEntryStatus.PENDING.value},
                    {
                        "status": OutboxEntryStatus.LEASED.value,
                        "lease_until": {"$lte": observed_at},
                    },
                ],
            },
            {
                "$set": {
                    "status": OutboxEntryStatus.LEASED.value,
                    "lease_owner": worker_id,
                    "lease_until": lease_until,
                    "updated_at": observed_at,
                },
                "$inc": {"attempt_count": 1},
            },
            sort=[("available_at", 1), ("command_id", 1)],
            return_document=True,
            session=session,
        )
        if document is None:
            return None
        try:
            return self._decode(document)
        except MalformedOutboxStorage as exc:
            mongo_id = document.get("_id")
            if mongo_id is None:
                raise MalformedOutboxStorage(
                    "malformed claimed command has no stable Mongo identity"
                ) from exc
            quarantined = self._database[_COMMANDS].find_one_and_update(
                {
                    "_id": mongo_id,
                    "tenant_id": self._tenant_id,
                    "status": OutboxEntryStatus.LEASED.value,
                    "lease_owner": worker_id,
                    "lease_until": {"$gt": observed_at},
                },
                {
                    "$set": {
                        "status": OutboxEntryStatus.DEAD_LETTER.value,
                        "last_reason_code": _MALFORMED_RECONCILIATION_REASON,
                        "updated_at": observed_at,
                    },
                    "$unset": {"lease_owner": "", "lease_until": ""},
                },
                return_document=True,
                session=session,
            )
            if quarantined is None:
                raise OutboxRetryableError(
                    "malformed command quarantine lost its exact lease"
                ) from None
            return None

    def find_receipt(self, *, idempotency_key: object) -> ExecutionReceipt | None:
        safe_key = require_opaque_lookup_id(idempotency_key, field_name="idempotency_key")
        try:
            document = self._database[_RECEIPTS].find_one(
                tenant_filter(self._tenant_id, {"idempotency_key": safe_key})
            )
        except Exception as exc:
            _raise_retryable_driver_error(exc, operation="receipt lookup")
            raise
        if document is None:
            return None
        try:
            record = receipt_record_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedOutboxStorage(
                f"stored execution receipt for {safe_key!r} is invalid"
            ) from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored receipt crossed tenant scope")
        return record.receipt

    def complete_with_receipt(
        self,
        *,
        command_id: object,
        worker_id: object,
        receipt: ExecutionReceipt,
        completed_at: datetime,
    ) -> ActionOutboxEntry:
        safe_command_id = require_opaque_lookup_id(command_id, field_name="command_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(completed_at, field_name="completed_at")
        if not isinstance(receipt, ExecutionReceipt):
            raise RepositoryContractError("outbox completion requires a strict receipt")
        if receipt.meta.tenant_id != self._tenant_id:
            raise RepositoryContractError("receipt crossed the repository tenant scope")
        completion_at = max(observed_at, receipt.meta.created_at)

        return self._run_transaction(
            lambda session: self._complete_with_run(
                command_id=safe_command_id,
                worker_id=safe_worker_id,
                receipt=receipt,
                observed_at=observed_at,
                completion_at=completion_at,
                session=session,
            )
        )

    def _complete_with_run(
        self,
        *,
        command_id: str,
        worker_id: str,
        receipt: ExecutionReceipt,
        observed_at: datetime,
        completion_at: datetime,
        session: object,
    ) -> ActionOutboxEntry:
        document = self._database[_COMMANDS].find_one(
            self._leased_filter(command_id, worker_id, observed_at),
            session=session,
        )
        if document is None:
            raise OutboxLeaseConflict(self._tenant_id, command_id)
        entry, run = self._run_for_entry(self._decode(document), session=session)
        settled_fence = settle_run_from_receipt(run.fence, entry.command, receipt)
        receipt_visible_from_sequence = None
        if (
            receipt.status == ReceiptStatus.COMPLETED
            and entry.command.action == ActionName.STORE_REPLY
        ):
            receipt_visible_from_sequence = self._store_reply_visibility_fence(
                run,
                session=session,
            )
        settled_run = run.model_copy(
            update={
                "schema_version": "3.0",
                "fence": settled_fence,
                "receipt": receipt,
                "receipt_visible_from_sequence": receipt_visible_from_sequence,
                "reason_code": receipt.result_code,
            }
        )
        # Validate the complete persisted contract before starting any write.
        settled_values = settled_run.model_dump(mode="python")
        if settled_run.trace_context is not None:
            settled_values["trace_context"] = settled_run.trace_context
        settled_run = RunRecord.model_validate(settled_values, strict=True)
        receipt_record = self._receipt_record(entry, receipt)
        self._insert_exact_receipt(receipt_record, session=session)

        if (
            receipt.status == ReceiptStatus.COMPLETED
            and entry.command.action != ActionName.STORE_REPLY
        ):
            if run.reply_plan is None:
                raise MalformedOutboxStorage("completed business run has no durable reply plan")
            # MongoDB stores BSON datetimes at millisecond precision, while the
            # prepared delivery bundle is also persisted as canonical JSON.
            # Ceiling the one newly-minted clock keeps both representations
            # byte-for-byte reconstructible without ever preceding the Receipt.
            projection_at = _ceil_to_bson_millisecond(completion_at)
            try:
                prepared = prepare_receipt_backed_delivery(
                    run.context,
                    run.reply_plan,
                    entry.command,
                    receipt,
                    projection_at,
                )
            except DeliveryProjectionNotReadyError:
                # The business executor may already have committed its mutation.
                # Retry only the recoverable clock-ordering rejection. Other
                # invariant and validation failures remain visible to supervision.
                raise OutboxCompletionProjectionError(
                    "receipt-backed delivery projection must be retried"
                ) from None
            self._insert_delivery_child(prepared, session=session)

        self._persist_run(settled_run, expected=run, session=session)
        completed = self._database[_COMMANDS].find_one_and_update(
            self._leased_filter(command_id, worker_id, completion_at),
            {
                "$set": {
                    "status": OutboxEntryStatus.COMPLETED.value,
                    "receipt_id": receipt.receipt_id,
                    "last_reason_code": receipt.result_code,
                    "updated_at": completion_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
            session=session,
        )
        if completed is None:
            raise OutboxLeaseConflict(self._tenant_id, command_id)
        return self._decode(completed)

    def _store_reply_visibility_fence(
        self,
        run: RunRecord,
        *,
        session: object,
    ) -> int:
        """Serialize receipt visibility with ingress on the conversation row.

        The returned sequence is the first future inbound watermark allowed to
        observe this proof. Updating the same conversation document that ingress
        updates gives Mongo transactions a causal order without relying on a
        caller timestamp captured before commit visibility.
        """

        conversation = self._database[_CONVERSATIONS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": run.conversation_id,
                    "user_id": run.context.subject_id,
                },
            ),
            {"$inc": {"delivery_proof_epoch": 1}},
            return_document=True,
            session=session,
        )
        if conversation is None:
            raise MalformedOutboxStorage(
                "completed StoreReply has no conversation visibility fence"
            )
        last_sequence = conversation.get("last_message_sequence")
        if (
            not isinstance(last_sequence, int)
            or isinstance(last_sequence, bool)
            or last_sequence < 1
        ):
            raise MalformedOutboxStorage(
                "conversation visibility fence has an invalid message sequence"
            )
        return last_sequence + 1

    def release_for_retry(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> ActionOutboxEntry:
        safe_command_id = require_opaque_lookup_id(command_id, field_name="command_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        next_available = _require_aware_datetime(available_at, field_name="available_at")
        if next_available < observed_at:
            raise ValueError("available_at cannot precede now")
        updates: dict[str, object] = {
            "status": OutboxEntryStatus.PENDING.value,
            "available_at": next_available,
            "last_reason_code": _require_reason_code(reason_code),
            "updated_at": observed_at,
        }
        trace = current_trace()
        if trace is not None:
            updates["trace_context"] = trace.model_dump(mode="python")
        try:
            document = self._database[_COMMANDS].find_one_and_update(
                self._leased_filter(safe_command_id, safe_worker_id, observed_at),
                {
                    "$set": updates,
                    "$unset": {"lease_owner": "", "lease_until": ""},
                },
                return_document=True,
            )
        except Exception as exc:
            _raise_retryable_driver_error(exc, operation="retry release")
            raise
        if document is None:
            raise OutboxLeaseConflict(self._tenant_id, safe_command_id)
        return self._decode(document)

    def dead_letter(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> ActionOutboxEntry:
        safe_command_id = require_opaque_lookup_id(command_id, field_name="command_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        safe_reason = _require_reason_code(reason_code)
        return self._run_transaction(
            lambda session: self._dead_letter_with_run(
                command_id=safe_command_id,
                worker_id=safe_worker_id,
                observed_at=observed_at,
                reason_code=safe_reason,
                session=session,
            )
        )

    def _dead_letter_with_run(
        self,
        *,
        command_id: str,
        worker_id: str,
        observed_at: datetime,
        reason_code: str,
        session: object,
    ) -> ActionOutboxEntry:
        document = self._database[_COMMANDS].find_one(
            self._leased_filter(command_id, worker_id, observed_at),
            session=session,
        )
        if document is None:
            raise OutboxLeaseConflict(self._tenant_id, command_id)
        entry, run = self._run_for_entry(self._decode(document), session=session)
        dead_fence = dead_letter_run(run.fence, entry.command)
        dead_run = run.model_copy(update={"fence": dead_fence, "reason_code": reason_code})
        self._persist_run(dead_run, expected=run, session=session)
        dead = self._database[_COMMANDS].find_one_and_update(
            self._leased_filter(command_id, worker_id, observed_at),
            {
                "$set": {
                    "status": OutboxEntryStatus.DEAD_LETTER.value,
                    "last_reason_code": reason_code,
                    "updated_at": observed_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
            session=session,
        )
        if dead is None:
            raise OutboxLeaseConflict(self._tenant_id, command_id)
        return self._decode(dead)

    def _receipt_record(
        self,
        entry: ActionOutboxEntry,
        receipt: ExecutionReceipt,
    ) -> ExecutionReceiptRecord:
        if entry.command_id != receipt.command_ref.artifact_id:
            raise RepositoryContractError("receipt names another outbox command")
        return self._receipt_record_for_command_id(entry.command_id, receipt)

    def _receipt_record_for_command_id(
        self,
        command_id: str,
        receipt: ExecutionReceipt,
    ) -> ExecutionReceiptRecord:
        return ExecutionReceiptRecord(
            tenant_id=self._tenant_id,
            run_id=receipt.meta.run_id,
            command_id=command_id,
            receipt_id=receipt.receipt_id,
            idempotency_key=receipt.idempotency_key,
            receipt=receipt,
            created_at=receipt.meta.created_at,
            trace_context=current_trace(),
        )

    def _insert_exact_receipt(
        self,
        record: ExecutionReceiptRecord,
        *,
        session: object,
    ) -> None:
        existing_by_key = self._load_receipt_record(
            record.idempotency_key,
            session=session,
        )
        existing_by_id = self._load_receipt_record_by_id(
            record.receipt_id,
            session=session,
        )
        existing = tuple(item for item in (existing_by_key, existing_by_id) if item is not None)
        if any(not _same_authoritative_payload(item, record) for item in existing):
            raise OutboxReceiptConflict(self._tenant_id, record.idempotency_key)
        if existing:
            return
        try:
            self._database[_RECEIPTS].insert_one(
                receipt_document_payload(record),
                session=session,
            )
        except Exception as exc:
            if not _is_duplicate_key_error(exc):
                raise
            # A duplicate raised by insert aborts a Mongo transaction.  Never
            # query or write in that transaction again: a fresh worker attempt
            # pre-reads and validates the winning exact record above.
            raise OutboxRetryableError(
                "concurrent execution receipt insert requires transaction retry"
            ) from exc

    def _insert_delivery_child(
        self,
        prepared: PreparedDeliveryRun,
        *,
        session: object,
    ) -> None:
        created_at = prepared.proposal.meta.created_at
        child = RunRecord(
            tenant_id=self._tenant_id,
            run_id=prepared.child_context.run_id,
            conversation_id=prepared.child_context.conversation_id,
            turn_id=prepared.child_context.turn_id,
            context=prepared.child_context,
            fence=prepared.child_fence,
            reason_code="receipt_backed_delivery_prepared",
            command=prepared.command,
            reply_plan=prepared.reply_plan,
            prepared_delivery=prepared,
            created_at=created_at,
            trace_context=current_trace(),
        )
        child_document = run_document_payload(child)
        child_document["_id"] = {
            "tenant_id": self._tenant_id,
            "run_id": child.run_id,
        }
        child_entry = ActionOutboxEntry(
            tenant_id=self._tenant_id,
            run_id=child.run_id,
            command_id=prepared.command.command_id,
            idempotency_key=prepared.command.idempotency_key,
            command=prepared.command,
            available_at=created_at,
            created_at=created_at,
            updated_at=created_at,
            trace_context=current_trace(),
        )
        existing_runs = tuple(
            item
            for item in (
                self._load_run(child.run_id, session=session),
                self._load_run_by_turn(child.turn_id, session=session),
            )
            if item is not None
        )
        if any(not _same_authoritative_payload(item, child) for item in existing_runs):
            raise OutboxReceiptConflict(
                self._tenant_id,
                prepared.source_receipt.idempotency_key,
            )
        if not existing_runs:
            try:
                self._database[_RUNS].insert_one(child_document, session=session)
            except Exception as exc:
                if not _is_duplicate_key_error(exc):
                    raise
                raise OutboxRetryableError(
                    "concurrent delivery run insert requires transaction retry"
                ) from exc

        existing_entries = tuple(
            item
            for item in (
                self._load(child_entry.command_id, session=session),
                self._load_entry_by_idempotency_key(
                    child_entry.idempotency_key,
                    session=session,
                ),
            )
            if item is not None
        )
        if any(
            not _same_authoritative_payload(item, child_entry)
            for item in existing_entries
        ):
            raise OutboxReceiptConflict(
                self._tenant_id,
                prepared.source_receipt.idempotency_key,
            )
        if not existing_entries:
            try:
                self._database[_COMMANDS].insert_one(
                    outbox_document_payload(child_entry),
                    session=session,
                )
            except Exception as exc:
                if not _is_duplicate_key_error(exc):
                    raise
                raise OutboxRetryableError(
                    "concurrent delivery command insert requires transaction retry"
                ) from exc

    def _run_for_entry(
        self,
        entry: ActionOutboxEntry,
        *,
        session: object,
    ) -> tuple[ActionOutboxEntry, RunRecord]:
        run = self._load_run(entry.run_id, session=session)
        if run is None:
            raise MalformedOutboxStorage("outbox command has no durable run")
        reconciled = self._entry_with_exact_run_command(entry, run)
        if reconciled is None:
            raise MalformedOutboxStorage("outbox command differs from its durable run command")
        return reconciled, run

    @staticmethod
    def _entry_with_exact_run_command(
        entry: ActionOutboxEntry,
        run: RunRecord | None,
    ) -> ActionOutboxEntry | None:
        """Use strict JSON provenance only for an exact BSON command projection."""

        if run is None or run.command is None:
            return None
        if entry.command == run.command:
            return entry
        if not is_bson_projection_of(entry.command, run.command):
            return None
        values = entry.model_dump(mode="python")
        if entry.trace_context is not None:
            values["trace_context"] = entry.trace_context
        values["command"] = run.command
        return ActionOutboxEntry.model_validate(values, strict=True)

    def _load_run(
        self,
        run_id: str,
        *,
        session: object | None,
    ) -> RunRecord | None:
        document = self._database[_RUNS].find_one(
            tenant_filter(self._tenant_id, {"run_id": run_id}),
            session=session,
        )
        if document is None:
            return None
        return self._decode_run(document)

    def _load_run_by_turn(
        self,
        turn_id: str,
        *,
        session: object | None,
    ) -> RunRecord | None:
        document = self._database[_RUNS].find_one(
            tenant_filter(self._tenant_id, {"turn_id": turn_id}),
            session=session,
        )
        if document is None:
            return None
        return self._decode_run(document)

    def _decode_run(self, document: Mapping[str, Any]) -> RunRecord:
        try:
            run = run_record_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedOutboxStorage("stored outbox run is invalid") from exc
        if run.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored outbox run crossed tenant scope")
        return run

    def _persist_run(
        self,
        updated: RunRecord,
        *,
        expected: RunRecord,
        session: object,
    ) -> RunRecord:
        payload = run_document_payload(
            updated,
            # This private transition path must drain already-authoritative v2
            # queue records after an upgrade. It also preserves the exact legacy
            # BSON projection when its JSON mirror predates the millisecond
            # fence. New launch writes still cannot bypass the public v3 codec.
            _allow_legacy_mixed_precision=(
                expected.schema_version == "2.0"
                or not delivery_mirror_is_bson_stable(expected)
            ),
        )
        document = self._database[_RUNS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "run_id": expected.run_id,
                    "fence.status": expected.fence.status.value,
                    "fence.run_revision": expected.fence.run_revision,
                    "command.command_id": (
                        expected.command.command_id if expected.command is not None else None
                    ),
                },
            ),
            {"$set": payload},
            return_document=True,
            session=session,
        )
        if document is None:
            command_id = (
                expected.command.command_id if expected.command is not None else expected.run_id
            )
            raise OutboxLeaseConflict(self._tenant_id, command_id)
        persisted = self._load_run(updated.run_id, session=session)
        if persisted != updated:
            raise MalformedOutboxStorage("run outcome write changed its strict payload")
        return persisted

    def _leased_filter(
        self,
        command_id: str,
        worker_id: str,
        observed_at: datetime,
    ) -> dict[str, Any]:
        return tenant_filter(
            self._tenant_id,
            {
                "command_id": command_id,
                "status": OutboxEntryStatus.LEASED.value,
                "lease_owner": worker_id,
                "lease_until": {"$gt": observed_at},
            },
        )

    def _load(
        self,
        command_id: str,
        *,
        session: object | None = None,
    ) -> ActionOutboxEntry | None:
        document = self._database[_COMMANDS].find_one(
            tenant_filter(self._tenant_id, {"command_id": command_id}),
            session=session,
        )
        if document is None:
            return None
        return self._decode(document)

    def _load_entry_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        session: object | None = None,
    ) -> ActionOutboxEntry | None:
        document = self._database[_COMMANDS].find_one(
            tenant_filter(self._tenant_id, {"idempotency_key": idempotency_key}),
            session=session,
        )
        if document is None:
            return None
        return self._decode(document)

    def _load_receipt_record(
        self,
        idempotency_key: str,
        *,
        session: object | None = None,
    ) -> ExecutionReceiptRecord | None:
        document = self._database[_RECEIPTS].find_one(
            tenant_filter(self._tenant_id, {"idempotency_key": idempotency_key}),
            session=session,
        )
        if document is None:
            return None
        try:
            record = receipt_record_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedOutboxStorage(
                f"stored execution receipt for {idempotency_key!r} is invalid"
            ) from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored receipt crossed tenant scope")
        return record

    def _load_receipt_record_by_id(
        self,
        receipt_id: str,
        *,
        session: object | None = None,
    ) -> ExecutionReceiptRecord | None:
        document = self._database[_RECEIPTS].find_one(
            tenant_filter(self._tenant_id, {"receipt_id": receipt_id}),
            session=session,
        )
        if document is None:
            return None
        try:
            record = receipt_record_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedOutboxStorage(
                f"stored execution receipt {receipt_id!r} is invalid"
            ) from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored receipt crossed tenant scope")
        return record

    def _decode(self, document: Mapping[str, Any]) -> ActionOutboxEntry:
        try:
            entry = outbox_entry_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedOutboxStorage("stored outbox entry is invalid") from exc
        if entry.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored outbox entry crossed tenant scope")
        return entry


def _require_reason_code(value: object) -> str:
    if type(value) is not str:
        raise RepositoryContractError("reason_code must be a string")
    normalized = value.strip()
    if not 1 <= len(normalized) <= 120:
        raise RepositoryContractError("reason_code must be a bounded reason string")
    return normalized


def _require_aware_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime")
    return value


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000


def _is_retryable_transaction_error(exc: Exception) -> bool:
    has_label = getattr(exc, "has_error_label", None)
    if callable(has_label):
        for label in (
            "TransientTransactionError",
            "UnknownTransactionCommitResult",
        ):
            try:
                if bool(has_label(label)):
                    return True
            except Exception:
                # Error inspection must never mask the original provider error.
                break
    details = getattr(exc, "details", None)
    if isinstance(details, Mapping):
        labels = details.get("errorLabels")
        if isinstance(labels, (list, tuple, set)) and any(
            label in {"TransientTransactionError", "UnknownTransactionCommitResult"}
            for label in labels
        ):
            return True
    return getattr(exc, "code", None) in {112, 244, 251}


def _raise_retryable_driver_error(exc: Exception, *, operation: str) -> None:
    if _is_retryable_transaction_error(exc):
        raise OutboxRetryableError(f"Mongo outbox {operation} must be retried") from exc


def _same_authoritative_payload(
    left: ActionOutboxEntry | ExecutionReceiptRecord | RunRecord,
    right: ActionOutboxEntry | ExecutionReceiptRecord | RunRecord,
) -> bool:
    """Telemetry sidecars never participate in business replay identity."""

    return left.model_dump(exclude={"trace_context"}) == right.model_dump(
        exclude={"trace_context"}
    )
