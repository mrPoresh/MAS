from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

from pydantic import ValidationError

from intent_platform.application.run_audit import RunAudit
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.context import RunContext
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.run_codec import (
    run_document_payload,
    run_record_from_document,
    sealed_turn_from_document,
)
from intent_platform.storage.run_models import (
    MalformedRunStorage,
    RunRecord,
    SealedTurnLeaseConflict,
    SealedTurnRecord,
)
from intent_platform.storage.tenant import (
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_SNAPSHOTS = "turn_snapshots"
_RUNS = "runs"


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


class MongoSealedTurnRepository:
    """Claim sealed turns for launch and record the runs they produce.

    A sealed turn is written by the assembly worker with no dispatch state at
    all, so "never launched and not currently leased" is expressed as the
    absence of those fields rather than as a status value. That keeps the
    assembly write path untouched: it does not need to know a launcher exists.

    A dead-lettered turn is the one exception that needs a mark of its own:
    "never launched" stays true of it forever, so only an explicit stamp can
    keep the claim from picking it up again.
    """

    def __init__(self, database: _Database, *, tenant_id: str) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def claim_sealed_turn(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> SealedTurnRecord | None:
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        expiry = _require_aware_datetime(lease_until, field_name="lease_until")
        if expiry <= observed_at:
            raise ValueError("lease_until must be after now")
        document = self._database[_SNAPSHOTS].find_one_and_update(
            {
                "tenant_id": self._tenant_id,
                "run_id": None,
                "dead_lettered_at": None,
                "$and": [
                    {
                        "$or": [
                            {"available_at": None},
                            {"available_at": {"$lte": observed_at}},
                        ]
                    },
                    {
                        "$or": [
                            {"lease_until": None},
                            {"lease_until": {"$lte": observed_at}},
                        ]
                    },
                ],
            },
            {
                "$set": {
                    "lease_owner": safe_worker_id,
                    "lease_until": expiry,
                    "available_at": observed_at,
                },
                "$inc": {"attempt_count": 1},
            },
            sort=[("closed_at", 1), ("turn_id", 1)],
            return_document=True,
        )
        if document is None:
            return None
        return self._decode_sealed_turn(document)

    def record_run(
        self,
        *,
        turn_id: object,
        worker_id: object,
        context: RunContext,
        fence: ActiveRunFence,
        reason_code: str,
        audit: RunAudit | None = None,
        now: datetime,
    ) -> SealedTurnRecord:
        safe_turn_id = require_opaque_lookup_id(turn_id, field_name="turn_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        if not isinstance(context, RunContext) or not isinstance(fence, ActiveRunFence):
            raise RepositoryContractError("record_run requires a strict context and fence")
        if context.tenant_id != self._tenant_id:
            raise RepositoryContractError("run context crossed the repository tenant scope")
        if context.turn_id != safe_turn_id:
            raise RepositoryContractError("run context belongs to another sealed turn")

        record = RunRecord(
            tenant_id=self._tenant_id,
            run_id=context.run_id,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id,
            context=context,
            fence=fence,
            reason_code=_require_reason_code(reason_code),
            audit=audit,
            created_at=observed_at,
        )
        document = run_document_payload(record)
        document["_id"] = {"tenant_id": self._tenant_id, "run_id": record.run_id}
        try:
            self._database[_RUNS].insert_one(document)
        except Exception as exc:
            if not _is_duplicate_key_error(exc):
                raise
            # The run id is derived from the sealed turn, so a duplicate means
            # this exact turn already launched. Redelivery must not fork a run.

        stamped = self._database[_SNAPSHOTS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": safe_turn_id,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {
                "$set": {
                    "run_id": record.run_id,
                    "last_reason_code": record.reason_code,
                    "lease_owner": None,
                    "lease_until": None,
                },
            },
            return_document=True,
        )
        if stamped is None:
            raise SealedTurnLeaseConflict(self._tenant_id, safe_turn_id)
        return self._decode_sealed_turn(stamped)

    def release_for_retry(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> SealedTurnRecord:
        safe_turn_id = require_opaque_lookup_id(turn_id, field_name="turn_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        next_available = _require_aware_datetime(available_at, field_name="available_at")
        if next_available < observed_at:
            raise ValueError("available_at cannot precede now")
        document = self._database[_SNAPSHOTS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": safe_turn_id,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {
                "$set": {
                    "available_at": next_available,
                    "last_reason_code": _require_reason_code(reason_code),
                    "lease_owner": None,
                    "lease_until": None,
                },
            },
            return_document=True,
        )
        if document is None:
            raise SealedTurnLeaseConflict(self._tenant_id, safe_turn_id)
        return self._decode_sealed_turn(document)

    def dead_letter(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> SealedTurnRecord:
        """Retire a turn that has spent its launch budget without producing a run.

        The lease fence is the same one release_for_retry uses: only the worker
        that currently holds the turn may retire it, so a worker whose lease has
        already expired cannot overrule the one that took over.
        """

        safe_turn_id = require_opaque_lookup_id(turn_id, field_name="turn_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        document = self._database[_SNAPSHOTS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": safe_turn_id,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {
                "$set": {
                    "dead_lettered_at": observed_at,
                    "last_reason_code": _require_reason_code(reason_code),
                    "lease_owner": None,
                    "lease_until": None,
                },
            },
            return_document=True,
        )
        if document is None:
            raise SealedTurnLeaseConflict(self._tenant_id, safe_turn_id)
        return self._decode_sealed_turn(document)

    def get_run(self, *, run_id: object) -> RunRecord | None:
        safe_run_id = require_opaque_lookup_id(run_id, field_name="run_id")
        document = self._database[_RUNS].find_one(
            tenant_filter(self._tenant_id, {"run_id": safe_run_id})
        )
        if document is None:
            return None
        try:
            record = run_record_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored run record is invalid") from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored run crossed tenant scope")
        return record

    def _decode_sealed_turn(self, document: Mapping[str, Any]) -> SealedTurnRecord:
        try:
            record = sealed_turn_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored sealed turn is invalid") from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored sealed turn crossed tenant scope")
        return record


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
