from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

from pydantic import ValidationError

from intent_platform.application.outbox import OutboxEntryStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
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
    OutboxIdempotencyConflict,
    OutboxLeaseConflict,
)
from intent_platform.storage.tenant import (
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_COMMANDS = "action_commands"
_RECEIPTS = "execution_receipts"


class _Collection(Protocol):
    def find_one(self, query: Mapping[str, Any]) -> dict[str, Any] | None: ...

    def insert_one(self, document: Mapping[str, Any]) -> object: ...

    def find_one_and_update(
        self,
        query: Mapping[str, Any],
        update: Mapping[str, Any],
        *,
        sort: list[tuple[str, int]] | None = ...,
        return_document: bool = ...,
    ) -> dict[str, Any] | None: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class MongoActionOutboxRepository:
    """Tenant-scoped durable outbox; the command row carries its own dispatch lease."""

    def __init__(self, database: _Database, *, tenant_id: str) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def enqueue(
        self,
        command: ActionCommand,
        *,
        run_id: str,
        available_at: datetime,
        created_at: datetime,
    ) -> ActionOutboxEntry:
        """Enqueue one command exactly once; a replay returns the durable original."""

        if not isinstance(command, ActionCommand):
            raise RepositoryContractError("outbox enqueue requires a strict ActionCommand")
        entry = ActionOutboxEntry(
            tenant_id=self._tenant_id,
            run_id=run_id,
            command_id=command.command_id,
            idempotency_key=command.idempotency_key,
            command=command,
            available_at=available_at,
            created_at=created_at,
            updated_at=created_at,
        )
        try:
            self._database[_COMMANDS].insert_one(outbox_document_payload(entry))
        except Exception as exc:
            if not _is_duplicate_key_error(exc):
                raise
            existing = self._load(command.command_id)
            if existing is None or existing.idempotency_key != command.idempotency_key:
                raise OutboxIdempotencyConflict(
                    self._tenant_id,
                    command.idempotency_key,
                ) from exc
            if existing.command != command:
                raise OutboxIdempotencyConflict(
                    self._tenant_id,
                    command.idempotency_key,
                ) from exc
            return existing
        return entry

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
                    "lease_owner": safe_worker_id,
                    "lease_until": expiry,
                    "updated_at": observed_at,
                },
                "$inc": {"attempt_count": 1},
            },
            sort=[("available_at", 1), ("command_id", 1)],
            return_document=True,
        )
        if document is None:
            return None
        return self._decode(document)

    def find_receipt(self, *, idempotency_key: object) -> ExecutionReceipt | None:
        safe_key = require_opaque_lookup_id(idempotency_key, field_name="idempotency_key")
        document = self._database[_RECEIPTS].find_one(
            tenant_filter(self._tenant_id, {"idempotency_key": safe_key})
        )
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

        record = ExecutionReceiptRecord(
            tenant_id=self._tenant_id,
            run_id=receipt.meta.run_id,
            command_id=safe_command_id,
            receipt_id=receipt.receipt_id,
            idempotency_key=receipt.idempotency_key,
            receipt=receipt,
            created_at=observed_at,
        )
        # The receipt is the durable proof of the mutation, so it lands first; a
        # crash here replays it on the next claim rather than mutating twice.
        try:
            self._database[_RECEIPTS].insert_one(receipt_document_payload(record))
        except Exception as exc:
            if not _is_duplicate_key_error(exc):
                raise

        document = self._database[_COMMANDS].find_one_and_update(
            self._leased_filter(safe_command_id, safe_worker_id, observed_at),
            {
                "$set": {
                    "status": OutboxEntryStatus.COMPLETED.value,
                    "receipt_id": receipt.receipt_id,
                    "last_reason_code": receipt.result_code,
                    "updated_at": observed_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
        )
        if document is None:
            raise OutboxLeaseConflict(self._tenant_id, safe_command_id)
        return self._decode(document)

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
        document = self._database[_COMMANDS].find_one_and_update(
            self._leased_filter(safe_command_id, safe_worker_id, observed_at),
            {
                "$set": {
                    "status": OutboxEntryStatus.PENDING.value,
                    "available_at": next_available,
                    "last_reason_code": _require_reason_code(reason_code),
                    "updated_at": observed_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
        )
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
        document = self._database[_COMMANDS].find_one_and_update(
            self._leased_filter(safe_command_id, safe_worker_id, observed_at),
            {
                "$set": {
                    "status": OutboxEntryStatus.DEAD_LETTER.value,
                    "last_reason_code": _require_reason_code(reason_code),
                    "updated_at": observed_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
        )
        if document is None:
            raise OutboxLeaseConflict(self._tenant_id, safe_command_id)
        return self._decode(document)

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

    def _load(self, command_id: str) -> ActionOutboxEntry | None:
        document = self._database[_COMMANDS].find_one(
            tenant_filter(self._tenant_id, {"command_id": command_id})
        )
        if document is None:
            return None
        return self._decode(document)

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
