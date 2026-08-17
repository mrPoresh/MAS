from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Protocol, cast

from pydantic import ValidationError

from intent_platform.domain.assembly import (
    TurnCandidate,
    append_message,
    snapshot_candidate,
    start_candidate,
)
from intent_platform.domain.context import MessageRecord, TurnSnapshot
from intent_platform.domain.enums import MessageAssemblyDisposition, TurnAssemblyStatus
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.storage.business_codec import (
    business_document_payload,
    conversation_from_document,
    message_from_document,
)
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    MessageDirection,
)
from intent_platform.storage.errors import MongoDriverUnavailable, RepositoryContractError
from intent_platform.storage.ingress_codec import (
    assembly_event_from_document,
    binding_from_document,
    candidate_record_from_document,
    ingress_document_payload,
    receipt_from_document,
    turn_snapshot_document_payload,
)
from intent_platform.storage.ingress_models import (
    AssemblyEventStatus,
    AssemblyLeaseConflict,
    AssemblySchedulingEvent,
    ConversationBindingConflict,
    ConversationBindingRecord,
    InboundPersistRequest,
    IngressConcurrencyError,
    IngressIdempotencyConflict,
    IngressPersistResult,
    IngressReceiptRecord,
    MalformedIngressStorage,
    MongoTransactionRequired,
    TurnCandidateRecord,
    utc_now,
)
from intent_platform.storage.tenant import (
    assert_tenant_scope,
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)


class _UpdateResult(Protocol):
    matched_count: int
    modified_count: int


class _Collection(Protocol):
    def find_one(
        self,
        query: Mapping[str, object],
        *,
        session: object | None = None,
    ) -> dict[str, object] | None: ...

    def find(
        self,
        query: Mapping[str, object],
        *,
        sort: list[tuple[str, int]],
        session: object | None = None,
    ) -> Iterable[dict[str, object]]: ...

    def insert_one(
        self,
        document: Mapping[str, object],
        *,
        session: object | None = None,
    ) -> object: ...

    def update_one(
        self,
        query: Mapping[str, object],
        update: Mapping[str, object],
        *,
        session: object | None = None,
    ) -> _UpdateResult: ...

    def find_one_and_update(
        self,
        query: Mapping[str, object],
        update: Mapping[str, object],
        *,
        sort: list[tuple[str, int]] | None = None,
        return_document: bool,
        session: object | None = None,
    ) -> dict[str, object] | None: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class _Session(Protocol):
    def __enter__(self) -> _Session: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> bool | None: ...

    def start_transaction(self) -> AbstractContextManager[object]: ...


class _Client(Protocol):
    def __getitem__(self, name: str) -> _Database: ...

    def start_session(self) -> _Session: ...

    def close(self) -> None: ...


Clock = Callable[[], datetime]
Sleeper = Callable[[float], None]


class MongoIngressRepository:
    """Persist-first Mongo adapter with transaction and tenant fences on every key."""

    def __init__(
        self,
        database: _Database,
        *,
        client: _Client,
        tenant_id: str,
        max_retries: int = 16,
        retry_base_delay: float = 0.002,
        retry_max_delay: float = 0.05,
        sleeper: Sleeper = time.sleep,
        clock: Clock = utc_now,
        owns_client: bool = False,
    ) -> None:
        if type(max_retries) is not int or not 1 <= max_retries <= 32:
            raise ValueError("max_retries must be an integer from 1 to 32")
        if (
            isinstance(retry_base_delay, bool)
            or not isinstance(retry_base_delay, (int, float))
            or not 0 <= retry_base_delay <= 1
        ):
            raise ValueError("retry_base_delay must be between 0 and 1 second")
        if (
            isinstance(retry_max_delay, bool)
            or not isinstance(retry_max_delay, (int, float))
            or not retry_base_delay <= retry_max_delay <= 2
        ):
            raise ValueError(
                "retry_max_delay must be at least base delay and at most 2 seconds"
            )
        if not callable(sleeper):
            raise TypeError("sleeper must be callable")
        self._database = database
        self._client = client
        self._tenant_id = require_tenant_id(tenant_id)
        self._max_retries = max_retries
        self._retry_base_delay = float(retry_base_delay)
        self._retry_max_delay = float(retry_max_delay)
        self._sleeper = sleeper
        self._clock = clock
        self._owns_client = owns_client

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @classmethod
    def from_uri(
        cls,
        uri: str,
        *,
        database: str,
        tenant_id: str,
        max_retries: int = 16,
    ) -> MongoIngressRepository:
        if not isinstance(uri, str) or not uri.strip():
            raise ValueError("MongoDB URI must be a non-empty string")
        database_name = require_opaque_lookup_id(database, field_name="database")
        try:
            from pymongo import MongoClient
        except (ImportError, ModuleNotFoundError) as exc:
            raise MongoDriverUnavailable() from exc

        client: MongoClient[dict[str, Any]] = MongoClient(uri, tz_aware=True)
        return cls(
            cast(_Database, client[database_name]),
            client=cast(_Client, client),
            tenant_id=tenant_id,
            max_retries=max_retries,
            owns_client=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def persist(self, request: InboundPersistRequest) -> IngressPersistResult:
        if not isinstance(request, InboundPersistRequest):
            raise RepositoryContractError("persist requires a strict InboundPersistRequest")
        persisted_at = max(self._validated_clock_value(), request.received_at)
        conversation_id = _stable_id("conversation", request.source, request.conversation_key)
        last_conflict: IngressConcurrencyError | None = None

        for attempt in range(self._max_retries):
            try:
                with self._client.start_session() as session, session.start_transaction():
                    return self._persist_in_transaction(
                        request,
                        conversation_id=conversation_id,
                        persisted_at=persisted_at,
                        session=session,
                    )
            except IngressConcurrencyError as exc:
                last_conflict = exc
                if attempt + 1 == self._max_retries:
                    raise
                self._sleep_before_retry(request, attempt=attempt)
            except Exception as exc:
                if _is_transaction_unsupported(exc):
                    raise MongoTransactionRequired() from exc
                if _is_duplicate_key_error(exc):
                    replay = self._find_existing_replay(request, session=None)
                    if replay is not None:
                        return replay
                    last_conflict = IngressConcurrencyError(
                        self._tenant_id,
                        conversation_id,
                    )
                    if attempt + 1 < self._max_retries:
                        self._sleep_before_retry(request, attempt=attempt)
                        continue
                    raise last_conflict from exc
                if _is_transient_transaction_error(exc):
                    last_conflict = IngressConcurrencyError(
                        self._tenant_id,
                        conversation_id,
                    )
                    if attempt + 1 == self._max_retries:
                        raise last_conflict from exc
                    self._sleep_before_retry(request, attempt=attempt)
                    continue
                raise

        if last_conflict is not None:
            raise last_conflict
        raise IngressConcurrencyError(self._tenant_id, conversation_id)

    def get_receipt(
        self,
        *,
        source: object,
        source_event_id: object,
    ) -> IngressReceiptRecord | None:
        safe_source = _require_source(source)
        safe_event_id = require_opaque_lookup_id(
            source_event_id,
            field_name="source_event_id",
        )
        document = self._database["ingress_receipts"].find_one(
            tenant_filter(
                self._tenant_id,
                {"source": safe_source, "source_event_id": safe_event_id},
            )
        )
        if document is None:
            return None
        return self._decode_receipt(document)

    def claim_due_event(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> AssemblySchedulingEvent | None:
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        expiry = _require_aware_datetime(lease_until, field_name="lease_until")
        if expiry <= observed_at:
            raise ValueError("lease_until must be after now")
        document = self._database["assembly_events"].find_one_and_update(
            {
                "tenant_id": self._tenant_id,
                "event_type": "turn_assembly_requested",
                "due_at": {"$lte": observed_at},
                "$or": [
                    {"status": AssemblyEventStatus.PENDING.value},
                    {
                        "status": AssemblyEventStatus.LEASED.value,
                        "lease_until": {"$lte": observed_at},
                    },
                ],
            },
            {
                "$set": {
                    "status": AssemblyEventStatus.LEASED.value,
                    "lease_owner": safe_worker_id,
                    "lease_until": expiry,
                    "updated_at": observed_at,
                },
                "$unset": {"completed_turn_id": ""},
                "$inc": {"attempt_count": 1},
            },
            sort=[
                ("due_at", 1),
                ("conversation_id", 1),
                ("high_watermark", 1),
                ("event_id", 1),
            ],
            return_document=True,
        )
        if document is None:
            return None
        return self._decode_event(document)

    def renew_event_lease(
        self,
        *,
        event_id: object,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> AssemblySchedulingEvent:
        safe_event_id = require_opaque_lookup_id(event_id, field_name="event_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        expiry = _require_aware_datetime(lease_until, field_name="lease_until")
        if expiry <= observed_at:
            raise ValueError("lease_until must be after now")
        document = self._database["assembly_events"].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "event_id": safe_event_id,
                    "status": AssemblyEventStatus.LEASED.value,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {"$set": {"lease_until": expiry, "updated_at": observed_at}},
            return_document=True,
        )
        if document is None:
            raise AssemblyLeaseConflict(self._tenant_id, safe_event_id)
        return self._decode_event(document)

    def release_event(
        self,
        *,
        event_id: object,
        worker_id: object,
        now: datetime,
        due_at: datetime,
    ) -> AssemblySchedulingEvent:
        safe_event_id = require_opaque_lookup_id(event_id, field_name="event_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        next_due_at = _require_aware_datetime(due_at, field_name="due_at")
        if next_due_at < observed_at:
            raise ValueError("due_at cannot precede now")
        document = self._database["assembly_events"].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "event_id": safe_event_id,
                    "status": AssemblyEventStatus.LEASED.value,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {
                "$set": {
                    "status": AssemblyEventStatus.PENDING.value,
                    "due_at": next_due_at,
                    "updated_at": observed_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
        )
        if document is None:
            raise AssemblyLeaseConflict(self._tenant_id, safe_event_id)
        return self._decode_event(document)

    def load_inbound_messages(
        self,
        *,
        conversation_id: object,
        after_sequence: int,
        through_sequence: int,
    ) -> tuple[BusinessMessageRecord, ...]:
        safe_conversation_id = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if type(through_sequence) is not int or through_sequence <= after_sequence:
            raise ValueError("through_sequence must be greater than after_sequence")
        if through_sequence - after_sequence > 10:
            raise ValueError("message load cannot exceed the 10-message turn ceiling")
        documents = self._database["messages"].find(
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": safe_conversation_id,
                    "direction": MessageDirection.INBOUND.value,
                    "sequence": {"$gt": after_sequence, "$lte": through_sequence},
                },
            ),
            sort=[("sequence", 1)],
        )
        records = tuple(self._decode_message(document) for document in documents)
        if any(record.conversation_id != safe_conversation_id for record in records):
            raise MalformedIngressStorage("stored message crossed conversation scope")
        return records

    def record_clarification_outcome(
        self,
        *,
        conversation_id: object,
        expected_revision: int,
        expected_attempts: int,
        understood: bool,
        observed_at: datetime,
    ) -> ConversationRecord:
        """CAS the single authoritative clarification counter on a conversation."""

        safe_conversation_id = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        if type(expected_attempts) is not int or not 0 <= expected_attempts <= 3:
            raise ValueError("expected_attempts must be an integer from 0 to 3")
        if type(understood) is not bool:
            raise ValueError("understood must be a bool")
        changed_at = _require_aware_datetime(observed_at, field_name="observed_at")
        collection = self._database["conversations"]
        document = collection.find_one(
            tenant_filter(
                self._tenant_id,
                {"conversation_id": safe_conversation_id},
            )
        )
        if document is None:
            raise RepositoryContractError("conversation does not exist")
        conversation = self._decode_conversation(document)
        if (
            conversation.revision != expected_revision
            or conversation.clarification_attempts != expected_attempts
        ):
            raise IngressConcurrencyError(self._tenant_id, safe_conversation_id)
        next_attempts = (
            0 if understood else min(conversation.clarification_attempts + 1, 3)
        )
        if next_attempts == conversation.clarification_attempts:
            return conversation
        next_updated_at = max(conversation.updated_at, changed_at)
        result = collection.update_one(
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": safe_conversation_id,
                    "revision": conversation.revision,
                    "clarification_attempts": conversation.clarification_attempts,
                },
            ),
            {
                "$set": {
                    "clarification_attempts": next_attempts,
                    "updated_at": next_updated_at,
                }
            },
        )
        if result.matched_count != 1 or result.modified_count != 1:
            raise IngressConcurrencyError(self._tenant_id, safe_conversation_id)
        return conversation.model_copy(
            update={
                "clarification_attempts": next_attempts,
                "updated_at": next_updated_at,
            }
        )

    def apply_leased_event(
        self,
        *,
        event_id: object,
        worker_id: object,
        observed_at: datetime,
        limits: ExecutionLimits | None = None,
    ) -> TurnCandidateRecord:
        """Atomically consume one outbox event into the durable open candidate."""

        safe_event_id = require_opaque_lookup_id(event_id, field_name="event_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        applied_at = _require_aware_datetime(observed_at, field_name="observed_at")
        pinned_limits = limits if limits is not None else ExecutionLimits()
        if not isinstance(pinned_limits, ExecutionLimits):
            raise RepositoryContractError("limits must be a strict ExecutionLimits")
        try:
            with self._client.start_session() as session, session.start_transaction():
                return self._apply_leased_event_in_transaction(
                    event_id=safe_event_id,
                    worker_id=safe_worker_id,
                    observed_at=applied_at,
                    limits=pinned_limits,
                    session=session,
                )
        except Exception as exc:
            if _is_transaction_unsupported(exc):
                raise MongoTransactionRequired() from exc
            if _is_duplicate_key_error(exc) or _is_transient_transaction_error(exc):
                raise IngressConcurrencyError(
                    self._tenant_id,
                    safe_event_id,
                ) from exc
            raise

    def claim_due_candidate(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> TurnCandidateRecord | None:
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        expiry = _require_aware_datetime(lease_until, field_name="lease_until")
        if expiry <= observed_at:
            raise ValueError("lease_until must be after now")
        document = self._database["turn_candidates"].find_one_and_update(
            {
                "tenant_id": self._tenant_id,
                "snapshot_id": None,
                "available_at": {"$lte": observed_at},
                "$or": [
                    {"lease_owner": None},
                    {"lease_until": {"$lte": observed_at}},
                ],
            },
            {
                "$set": {
                    "lease_owner": safe_worker_id,
                    "lease_until": expiry,
                    "updated_at": observed_at,
                }
            },
            sort=[("available_at", 1), ("created_at", 1), ("turn_id", 1)],
            return_document=True,
        )
        if document is None:
            return None
        return self._decode_candidate(document)

    def renew_candidate_lease(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> TurnCandidateRecord:
        safe_turn_id = require_opaque_lookup_id(turn_id, field_name="turn_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        expiry = _require_aware_datetime(lease_until, field_name="lease_until")
        if expiry <= observed_at:
            raise ValueError("lease_until must be after now")
        document = self._database["turn_candidates"].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": safe_turn_id,
                    "snapshot_id": None,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {"$set": {"lease_until": expiry, "updated_at": observed_at}},
            return_document=True,
        )
        if document is None:
            raise AssemblyLeaseConflict(self._tenant_id, safe_turn_id)
        return self._decode_candidate(document)

    def release_candidate_lease(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        due_at: datetime,
    ) -> TurnCandidateRecord:
        safe_turn_id = require_opaque_lookup_id(turn_id, field_name="turn_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        next_available_at = _require_aware_datetime(due_at, field_name="due_at")
        if next_available_at < observed_at:
            raise ValueError("due_at cannot precede now")
        collection = self._database["turn_candidates"]
        current_document = collection.find_one(
            tenant_filter(self._tenant_id, {"turn_id": safe_turn_id})
        )
        if current_document is None:
            raise AssemblyLeaseConflict(self._tenant_id, safe_turn_id)
        current = self._decode_candidate(current_document)
        if next_available_at < current.next_due_at:
            raise ValueError("due_at cannot precede the candidate domain deadline")
        document = collection.find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": safe_turn_id,
                    "snapshot_id": None,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                    "next_due_at": current.next_due_at,
                },
            ),
            {
                "$set": {
                    "available_at": next_available_at,
                    "updated_at": observed_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
        )
        if document is None:
            raise AssemblyLeaseConflict(self._tenant_id, safe_turn_id)
        return self._decode_candidate(document)

    def complete_with_turn(
        self,
        *,
        worker_id: object,
        candidate: TurnCandidate,
        snapshot: TurnSnapshot,
        completed_at: datetime,
    ) -> TurnCandidateRecord:
        """Persist an immutable snapshot and close its leased candidate atomically."""

        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        if not isinstance(candidate, TurnCandidate) or not isinstance(snapshot, TurnSnapshot):
            raise RepositoryContractError(
                "complete_with_turn requires strict TurnCandidate and TurnSnapshot"
            )
        assert_tenant_scope(self._tenant_id, candidate.tenant_id)
        assert_tenant_scope(self._tenant_id, snapshot.tenant_id)
        if snapshot_candidate(candidate) != snapshot:
            raise RepositoryContractError("snapshot is not derived from the supplied candidate")
        observed_at = _require_aware_datetime(completed_at, field_name="completed_at")
        try:
            with self._client.start_session() as session, session.start_transaction():
                collection = self._database["turn_candidates"]
                document = collection.find_one(
                    tenant_filter(self._tenant_id, {"turn_id": candidate.turn_id}),
                    session=session,
                )
                if document is None:
                    raise AssemblyLeaseConflict(self._tenant_id, candidate.turn_id)
                stored = self._decode_candidate(document)
                if stored.snapshot_id is not None:
                    if stored.snapshot_id == snapshot.turn_id and stored.candidate == candidate:
                        return stored
                    raise AssemblyLeaseConflict(self._tenant_id, candidate.turn_id)
                if (
                    stored.lease_owner != safe_worker_id
                    or stored.lease_until is None
                    or stored.lease_until <= observed_at
                ):
                    raise AssemblyLeaseConflict(self._tenant_id, candidate.turn_id)
                later_event = self._database["assembly_events"].find_one(
                    tenant_filter(
                        self._tenant_id,
                        {
                            "conversation_id": candidate.conversation_id,
                            "high_watermark": {"$gt": candidate.high_watermark},
                            "status": {"$ne": AssemblyEventStatus.COMPLETED.value},
                        },
                    ),
                    session=session,
                )
                if later_event is not None:
                    raise IngressConcurrencyError(
                        self._tenant_id,
                        candidate.conversation_id,
                    )
                conversation_document = self._database["conversations"].find_one(
                    tenant_filter(
                        self._tenant_id,
                        {"conversation_id": candidate.conversation_id},
                    ),
                    session=session,
                )
                if conversation_document is None:
                    raise MalformedIngressStorage(
                        "turn candidate references a missing conversation"
                    )
                conversation = self._decode_conversation(conversation_document)
                if stored.candidate.status == TurnAssemblyStatus.OPEN:
                    if (
                        candidate.assembly_revision != stored.candidate.assembly_revision + 1
                        or candidate.messages != stored.candidate.messages
                        or candidate.status != TurnAssemblyStatus.CLOSED
                    ):
                        raise RepositoryContractError(
                            "closed candidate is not the next revision of persisted state"
                        )
                    if (
                        conversation.revision != candidate.conversation_revision
                        or conversation.last_message_sequence != candidate.high_watermark
                    ):
                        raise IngressConcurrencyError(
                            self._tenant_id,
                            candidate.conversation_id,
                        )
                else:
                    if stored.candidate != candidate:
                        raise RepositoryContractError(
                            "supplied candidate differs from persisted closed state"
                        )
                    if (
                        conversation.revision < candidate.conversation_revision
                        or conversation.last_message_sequence < candidate.high_watermark
                    ):
                        raise MalformedIngressStorage(
                            "conversation moved behind a closed turn candidate"
                        )

                conversation_fence = self._database["conversations"].update_one(
                    tenant_filter(
                        self._tenant_id,
                        {
                            "conversation_id": conversation.conversation_id,
                            "revision": conversation.revision,
                            "last_message_sequence": conversation.last_message_sequence,
                            "updated_at": conversation.updated_at,
                        },
                    ),
                    {
                        "$set": {
                            "updated_at": max(conversation.updated_at, observed_at),
                        }
                    },
                    session=session,
                )
                if conversation_fence.matched_count != 1:
                    raise IngressConcurrencyError(
                        self._tenant_id,
                        candidate.conversation_id,
                    )

                snapshot_document = turn_snapshot_document_payload(snapshot)
                snapshot_document["_id"] = {
                    "tenant_id": self._tenant_id,
                    "turn_id": snapshot.turn_id,
                }
                self._database["turn_snapshots"].insert_one(
                    snapshot_document,
                    session=session,
                )
                candidate_value = ingress_document_payload(
                    stored.model_copy(
                        update={
                            "candidate": candidate,
                            "next_due_at": _candidate_due_at(candidate),
                            "snapshot_id": snapshot.turn_id,
                            "lease_owner": None,
                            "lease_until": None,
                            "updated_at": observed_at,
                        }
                    )
                )["candidate"]
                updated = collection.find_one_and_update(
                    tenant_filter(
                        self._tenant_id,
                        {
                            "turn_id": candidate.turn_id,
                            "candidate.assembly_revision": stored.candidate.assembly_revision,
                            "lease_owner": safe_worker_id,
                            "lease_until": stored.lease_until,
                            "snapshot_id": None,
                        },
                    ),
                    {
                        "$set": {
                            "candidate": candidate_value,
                            "next_due_at": _candidate_due_at(candidate),
                            "snapshot_id": snapshot.turn_id,
                            "updated_at": observed_at,
                        },
                        "$unset": {"lease_owner": "", "lease_until": ""},
                    },
                    return_document=True,
                    session=session,
                )
                if updated is None:
                    raise AssemblyLeaseConflict(self._tenant_id, candidate.turn_id)
                return self._decode_candidate(updated)
        except Exception as exc:
            if _is_transaction_unsupported(exc):
                raise MongoTransactionRequired() from exc
            if _is_duplicate_key_error(exc) or _is_transient_transaction_error(exc):
                raise IngressConcurrencyError(
                    self._tenant_id,
                    candidate.conversation_id,
                ) from exc
            raise

    def _apply_leased_event_in_transaction(
        self,
        *,
        event_id: str,
        worker_id: str,
        observed_at: datetime,
        limits: ExecutionLimits,
        session: object,
    ) -> TurnCandidateRecord:
        events = self._database["assembly_events"]
        event_document = events.find_one(
            tenant_filter(self._tenant_id, {"event_id": event_id}),
            session=session,
        )
        if event_document is None:
            raise AssemblyLeaseConflict(self._tenant_id, event_id)
        event = self._decode_event(event_document)
        if event.status == AssemblyEventStatus.COMPLETED:
            if event.completed_turn_id is None:
                raise MalformedIngressStorage("completed event has no candidate turn")
            completed = self._load_candidate(
                event.completed_turn_id,
                session=session,
            )
            if completed is None:
                raise MalformedIngressStorage(
                    "completed event references a missing turn candidate"
                )
            return completed
        if (
            event.status != AssemblyEventStatus.LEASED
            or event.lease_owner != worker_id
            or event.lease_until is None
            or event.lease_until <= observed_at
        ):
            raise AssemblyLeaseConflict(self._tenant_id, event_id)

        earlier = events.find_one(
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": event.conversation_id,
                    "high_watermark": {"$lt": event.high_watermark},
                    "status": {"$ne": AssemblyEventStatus.COMPLETED.value},
                },
            ),
            session=session,
        )
        if earlier is not None:
            raise IngressConcurrencyError(self._tenant_id, event.conversation_id)

        message_document = self._database["messages"].find_one(
            tenant_filter(
                self._tenant_id,
                {"message_id": event.trigger_message_id},
            ),
            session=session,
        )
        if message_document is None:
            raise MalformedIngressStorage("assembly event references a missing message")
        canonical_message = self._decode_message(message_document)
        if (
            canonical_message.conversation_id != event.conversation_id
            or canonical_message.sequence != event.high_watermark
            or canonical_message.direction != MessageDirection.INBOUND
            or canonical_message.source_event_id is None
        ):
            raise MalformedIngressStorage("assembly event contradicts its canonical message")
        message = MessageRecord(
            tenant_id=canonical_message.tenant_id,
            message_id=canonical_message.message_id,
            conversation_id=canonical_message.conversation_id,
            source_event_id=canonical_message.source_event_id,
            sequence=canonical_message.sequence,
            text=canonical_message.text,
            received_at=canonical_message.created_at,
        )

        candidate_collection = self._database["turn_candidates"]
        active_document = candidate_collection.find_one(
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": event.conversation_id,
                    "candidate.status": TurnAssemblyStatus.OPEN.value,
                    "snapshot_id": None,
                },
            ),
            session=session,
        )
        if active_document is None:
            target = self._start_candidate_record(
                message,
                observed_at=observed_at,
                limits=limits,
                session=session,
            )
        else:
            active = self._decode_candidate(active_document)
            if active.lease_owner is not None:
                if active.lease_until is None or active.lease_until > observed_at:
                    raise IngressConcurrencyError(
                        self._tenant_id,
                        event.conversation_id,
                    )
                reclaimed_document = candidate_collection.find_one_and_update(
                    tenant_filter(
                        self._tenant_id,
                        {
                            "turn_id": active.turn_id,
                            "candidate.status": TurnAssemblyStatus.OPEN.value,
                            "candidate.assembly_revision": (
                                active.candidate.assembly_revision
                            ),
                            "snapshot_id": None,
                            "lease_owner": active.lease_owner,
                            "lease_until": active.lease_until,
                        },
                    ),
                    {
                        "$set": {"updated_at": observed_at},
                        "$unset": {"lease_owner": "", "lease_until": ""},
                    },
                    return_document=True,
                    session=session,
                )
                if reclaimed_document is None:
                    raise IngressConcurrencyError(
                        self._tenant_id,
                        event.conversation_id,
                    )
                active = self._decode_candidate(reclaimed_document)
            result = append_message(active.candidate, message, observed_at=observed_at)
            if result.disposition == MessageAssemblyDisposition.REJECTED_OVERSIZE:
                raise RepositoryContractError("message exceeds pinned candidate limits")
            if result.candidate is None:
                raise RepositoryContractError("assembly result lost its candidate")
            if result.disposition == MessageAssemblyDisposition.ROLLOVER_REQUIRED:
                if result.unconsumed_message is None:
                    raise RepositoryContractError("rollover lost its triggering message")
                self._replace_candidate(
                    active,
                    result.candidate,
                    observed_at=observed_at,
                    session=session,
                )
                target = self._start_candidate_record(
                    result.unconsumed_message,
                    observed_at=observed_at,
                    limits=limits,
                    session=session,
                )
            elif result.disposition == MessageAssemblyDisposition.DUPLICATE:
                target = active
            else:
                target = self._replace_candidate(
                    active,
                    result.candidate,
                    observed_at=observed_at,
                    session=session,
                )

        updated_event = events.find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "event_id": event.event_id,
                    "status": AssemblyEventStatus.LEASED.value,
                    "lease_owner": worker_id,
                    "lease_until": event.lease_until,
                    "updated_at": event.updated_at,
                },
            ),
            {
                "$set": {
                    "status": AssemblyEventStatus.COMPLETED.value,
                    "completed_turn_id": target.turn_id,
                    "updated_at": observed_at,
                },
                "$unset": {"lease_owner": "", "lease_until": ""},
            },
            return_document=True,
            session=session,
        )
        if updated_event is None:
            raise AssemblyLeaseConflict(self._tenant_id, event.event_id)
        self._decode_event(updated_event)
        return target

    def _start_candidate_record(
        self,
        message: MessageRecord,
        *,
        observed_at: datetime,
        limits: ExecutionLimits,
        session: object,
    ) -> TurnCandidateRecord:
        result = start_candidate(
            message,
            turn_id=_stable_id("turn", message.conversation_id, message.message_id),
            observed_at=observed_at,
            limits=limits,
        )
        if result.candidate is None:
            raise RepositoryContractError("message exceeds pinned candidate limits")
        candidate = result.candidate
        record = TurnCandidateRecord(
            tenant_id=self._tenant_id,
            conversation_id=candidate.conversation_id,
            turn_id=candidate.turn_id,
            candidate=candidate,
            next_due_at=_candidate_due_at(candidate),
            available_at=_candidate_due_at(candidate),
            created_at=observed_at,
            updated_at=observed_at,
        )
        document = ingress_document_payload(record)
        document["_id"] = {
            "tenant_id": self._tenant_id,
            "turn_id": record.turn_id,
        }
        self._database["turn_candidates"].insert_one(document, session=session)
        return record

    def _replace_candidate(
        self,
        stored: TurnCandidateRecord,
        candidate: TurnCandidate,
        *,
        observed_at: datetime,
        session: object,
    ) -> TurnCandidateRecord:
        assert_tenant_scope(self._tenant_id, candidate.tenant_id)
        replacement = stored.model_copy(
            update={
                "candidate": candidate,
                "next_due_at": _candidate_due_at(candidate),
                "available_at": _candidate_due_at(candidate),
                "updated_at": observed_at,
            }
        )
        candidate_value = ingress_document_payload(replacement)["candidate"]
        result = self._database["turn_candidates"].update_one(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": stored.turn_id,
                    "candidate.assembly_revision": stored.candidate.assembly_revision,
                    "lease_owner": None,
                    "snapshot_id": None,
                },
            ),
            {
                "$set": {
                    "candidate": candidate_value,
                    "next_due_at": replacement.next_due_at,
                    "available_at": replacement.available_at,
                    "updated_at": observed_at,
                }
            },
            session=session,
        )
        if result.matched_count != 1 or result.modified_count != 1:
            raise IngressConcurrencyError(self._tenant_id, stored.conversation_id)
        return replacement

    def _load_candidate(
        self,
        turn_id: str,
        *,
        session: object | None,
    ) -> TurnCandidateRecord | None:
        document = self._database["turn_candidates"].find_one(
            tenant_filter(self._tenant_id, {"turn_id": turn_id}),
            session=session,
        )
        return None if document is None else self._decode_candidate(document)

    def _persist_in_transaction(
        self,
        request: InboundPersistRequest,
        *,
        conversation_id: str,
        persisted_at: datetime,
        session: object,
    ) -> IngressPersistResult:
        replay = self._find_existing_replay(request, session=session)
        if replay is not None:
            return replay

        binding = self._load_or_create_binding(
            request,
            conversation_id=conversation_id,
            persisted_at=persisted_at,
            session=session,
        )
        conversation, sequence = self._advance_conversation(
            request,
            binding=binding,
            session=session,
        )
        message_id = _stable_id("message", request.source, request.source_event_id)
        event_id = _stable_id("assembly", request.source, request.source_event_id)

        message = BusinessMessageRecord(
            tenant_id=self._tenant_id,
            message_id=message_id,
            conversation_id=conversation.conversation_id,
            user_id=request.identity.user_id,
            sequence=sequence,
            direction=MessageDirection.INBOUND,
            text=request.message_text,
            language=request.source_language,
            source_event_id=request.source_event_id,
            created_at=conversation.updated_at,
        )
        message_document = business_document_payload(message)
        message_document["_id"] = {
            "tenant_id": self._tenant_id,
            "message_id": message.message_id,
        }
        self._database["messages"].insert_one(message_document, session=session)

        event = AssemblySchedulingEvent(
            tenant_id=self._tenant_id,
            event_id=event_id,
            conversation_id=conversation.conversation_id,
            trigger_message_id=message.message_id,
            target_revision=conversation.revision,
            high_watermark=message.sequence,
            due_at=persisted_at,
            created_at=persisted_at,
            updated_at=persisted_at,
        )
        event_document = ingress_document_payload(event)
        event_document["_id"] = {
            "tenant_id": self._tenant_id,
            "event_id": event.event_id,
        }
        self._database["assembly_events"].insert_one(event_document, session=session)

        receipt = IngressReceiptRecord(
            tenant_id=self._tenant_id,
            receipt_id=_stable_id("receipt", request.source, request.source_event_id),
            source=request.source,
            source_event_id=request.source_event_id,
            idempotency_key=request.idempotency_key,
            request_fingerprint=request.idempotency_fingerprint(),
            conversation_id=conversation.conversation_id,
            message_id=message.message_id,
            assembly_event_id=event.event_id,
            conversation_revision=conversation.revision,
            message_sequence=message.sequence,
            identity=request.identity,
            received_at=request.received_at,
            persisted_at=persisted_at,
        )
        receipt_document = ingress_document_payload(receipt)
        receipt_document["_id"] = {
            "tenant_id": self._tenant_id,
            "source": receipt.source,
            "source_event_id": receipt.source_event_id,
        }
        self._database["ingress_receipts"].insert_one(receipt_document, session=session)
        return _result_from_receipt(receipt, replayed=False)

    def _load_or_create_binding(
        self,
        request: InboundPersistRequest,
        *,
        conversation_id: str,
        persisted_at: datetime,
        session: object,
    ) -> ConversationBindingRecord:
        collection = self._database["conversation_bindings"]
        query = tenant_filter(
            self._tenant_id,
            {"source": request.source, "conversation_key": request.conversation_key},
        )
        document = collection.find_one(query, session=session)
        if document is not None:
            binding = self._decode_binding(document)
            if binding.identity != request.identity:
                raise ConversationBindingConflict(
                    self._tenant_id,
                    request.source,
                    request.conversation_key,
                )
            return binding

        binding = ConversationBindingRecord(
            tenant_id=self._tenant_id,
            source=request.source,
            conversation_key=request.conversation_key,
            conversation_id=conversation_id,
            identity=request.identity,
            created_at=persisted_at,
        )
        payload = ingress_document_payload(binding)
        payload["_id"] = {
            "tenant_id": self._tenant_id,
            "source": binding.source,
            "conversation_key": binding.conversation_key,
        }
        collection.insert_one(payload, session=session)
        return binding

    def _advance_conversation(
        self,
        request: InboundPersistRequest,
        *,
        binding: ConversationBindingRecord,
        session: object,
    ) -> tuple[ConversationRecord, int]:
        collection = self._database["conversations"]
        query = tenant_filter(
            self._tenant_id,
            {"conversation_id": binding.conversation_id},
        )
        document = collection.find_one(query, session=session)
        if document is None:
            conversation = ConversationRecord(
                tenant_id=self._tenant_id,
                conversation_id=binding.conversation_id,
                user_id=request.identity.user_id,
                preferred_language=request.source_language,
                revision=1,
                last_message_sequence=1,
                created_at=request.received_at,
                updated_at=request.received_at,
            )
            payload = business_document_payload(conversation)
            payload["_id"] = {
                "tenant_id": self._tenant_id,
                "conversation_id": conversation.conversation_id,
            }
            collection.insert_one(payload, session=session)
            return conversation, 1

        conversation = self._decode_conversation(document)
        if conversation.user_id != request.identity.user_id or conversation.closed_at is not None:
            raise ConversationBindingConflict(
                self._tenant_id,
                request.source,
                request.conversation_key,
            )
        next_revision = conversation.revision + 1
        next_sequence = conversation.last_message_sequence + 1
        next_updated_at = max(conversation.updated_at, request.received_at)
        result = collection.update_one(
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": conversation.conversation_id,
                    "user_id": conversation.user_id,
                    "revision": conversation.revision,
                    "last_message_sequence": conversation.last_message_sequence,
                },
            ),
            {
                "$set": {
                    "preferred_language": request.source_language,
                    "revision": next_revision,
                    "last_message_sequence": next_sequence,
                    "updated_at": next_updated_at,
                }
            },
            session=session,
        )
        if result.matched_count != 1 or result.modified_count != 1:
            raise IngressConcurrencyError(self._tenant_id, conversation.conversation_id)
        return (
            conversation.model_copy(
                update={
                    "preferred_language": request.source_language,
                    "revision": next_revision,
                    "last_message_sequence": next_sequence,
                    "updated_at": next_updated_at,
                }
            ),
            next_sequence,
        )

    def _find_existing_replay(
        self,
        request: InboundPersistRequest,
        *,
        session: object | None,
    ) -> IngressPersistResult | None:
        collection = self._database["ingress_receipts"]
        source_document = collection.find_one(
            tenant_filter(
                self._tenant_id,
                {"source": request.source, "source_event_id": request.source_event_id},
            ),
            session=session,
        )
        key_document = collection.find_one(
            tenant_filter(
                self._tenant_id,
                {"idempotency_key": request.idempotency_key},
            ),
            session=session,
        )
        if source_document is None and key_document is None:
            return None
        if source_document is None or key_document is None:
            raise IngressIdempotencyConflict(self._tenant_id)
        source_receipt = self._decode_receipt(source_document)
        key_receipt = self._decode_receipt(key_document)
        if (
            source_receipt != key_receipt
            or source_receipt.request_fingerprint != request.idempotency_fingerprint()
            or source_receipt.source != request.source
            or source_receipt.source_event_id != request.source_event_id
            or source_receipt.idempotency_key != request.idempotency_key
        ):
            raise IngressIdempotencyConflict(self._tenant_id)
        return _result_from_receipt(source_receipt, replayed=True)

    def _validated_clock_value(self) -> datetime:
        return _require_aware_datetime(self._clock(), field_name="clock")

    def _sleep_before_retry(
        self,
        request: InboundPersistRequest,
        *,
        attempt: int,
    ) -> None:
        if self._retry_base_delay == 0:
            return
        exponential = min(
            self._retry_max_delay,
            self._retry_base_delay * (2**attempt),
        )
        fingerprint_seed = int(request.idempotency_fingerprint()[:8], 16)
        jitter = 0.75 + (fingerprint_seed % 1001) / 2000
        self._sleeper(min(self._retry_max_delay, exponential * jitter))

    def _decode_binding(self, document: Mapping[str, object]) -> ConversationBindingRecord:
        try:
            record = binding_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise MalformedIngressStorage("stored conversation binding is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record

    def _decode_receipt(self, document: Mapping[str, object]) -> IngressReceiptRecord:
        try:
            record = receipt_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise MalformedIngressStorage("stored ingress receipt is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record

    def _decode_event(self, document: Mapping[str, object]) -> AssemblySchedulingEvent:
        try:
            record = assembly_event_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise MalformedIngressStorage("stored assembly event is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record

    def _decode_candidate(self, document: Mapping[str, object]) -> TurnCandidateRecord:
        try:
            record = candidate_record_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise MalformedIngressStorage("stored turn candidate is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record

    def _decode_conversation(self, document: Mapping[str, object]) -> ConversationRecord:
        try:
            record = conversation_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise MalformedIngressStorage("stored conversation is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record

    def _decode_message(self, document: Mapping[str, object]) -> BusinessMessageRecord:
        try:
            record = message_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise MalformedIngressStorage("stored message is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record


def _result_from_receipt(
    receipt: IngressReceiptRecord,
    *,
    replayed: bool,
) -> IngressPersistResult:
    return IngressPersistResult(
        tenant_id=receipt.tenant_id,
        receipt_id=receipt.receipt_id,
        conversation_id=receipt.conversation_id,
        message_id=receipt.message_id,
        assembly_event_id=receipt.assembly_event_id,
        conversation_revision=receipt.conversation_revision,
        message_sequence=receipt.message_sequence,
        replayed=replayed,
    )


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:40]
    return f"{prefix}-{digest}"


def _candidate_due_at(candidate: TurnCandidate) -> datetime:
    if candidate.status == TurnAssemblyStatus.OPEN:
        return min(candidate.quiet_due_at, candidate.hard_due_at)
    if candidate.closed_at is None:
        raise RepositoryContractError("closed candidate has no closure time")
    return candidate.closed_at


def _require_source(value: object) -> str:
    source = require_opaque_lookup_id(value, field_name="source")
    if re.fullmatch(r"[a-z][a-z0-9_.-]{1,63}", source) is None:
        raise ValueError("source must satisfy the canonical source-name contract")
    return source


def _require_aware_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime")
    return value


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000 or type(exc).__name__ == "DuplicateKeyError"


def _is_transient_transaction_error(exc: Exception) -> bool:
    has_label = getattr(exc, "has_error_label", None)
    if callable(has_label):
        if bool(has_label("TransientTransactionError")):
            return True
        if bool(has_label("UnknownTransactionCommitResult")):
            return True
    return getattr(exc, "code", None) in {112, 244, 251}


def _is_transaction_unsupported(exc: Exception) -> bool:
    if getattr(exc, "code", None) == 20:
        return True
    message = str(exc).lower()
    return "transaction numbers are only allowed" in message
