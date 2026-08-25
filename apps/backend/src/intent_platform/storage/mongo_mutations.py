from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast

from intent_platform.application.action_executors import (
    ConversationMutation,
    MutationDeadlineExpired,
    MutationReplayConflict,
    MutationTransientError,
    ReplyReplayConflict,
    SubjectRoleGrant,
    operator_handoff_content_fingerprint,
    reply_content_fingerprint,
    subject_role_grant_content_fingerprint,
)
from intent_platform.domain.base import fingerprint_text
from intent_platform.storage.business_models import MessageDirection
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.tenant import (
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_USERS = "users"
_CONVERSATIONS = "conversations"
_MESSAGES = "messages"
_ACTION_MUTATIONS = "action_mutations"
_DELIVERY_PROVENANCE = "delivery_provenance"
_DELIVERY_SCHEMA_VERSION = "1.0"
_MUTATION_SCHEMA_VERSION = "1.0"
_LANGUAGE = re.compile(r"^[a-z]{2,3}(?:-[A-Z]{2})?$")
_FINGERPRINT = re.compile(r"^[a-f0-9]{64}$")
_PROVENANCE_FIELDS = frozenset(
    {
        "schema_version",
        "idempotency_key",
        "content_fingerprint",
        "minimum_conversation_revision",
        "before_conversation_revision",
        "after_conversation_revision",
    }
)
_MUTATION_FIELDS = frozenset(
    {
        "schema_version",
        "tenant_id",
        "idempotency_key",
        "mutation_kind",
        "target_id",
        "content_fingerprint",
        "before_revision",
        "after_revision",
        "committed_at",
    }
)


class MongoMutationError(RuntimeError):
    """A revision-fenced write could not be completed safely."""


class _MutationNotApplied(RuntimeError):
    """Abort a claimed transaction when its exact business fence did not match."""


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
        return_document: bool = ...,
        session: object | None = ...,
    ) -> dict[str, Any] | None: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class _Session(AbstractContextManager["_Session"], Protocol):
    def start_transaction(self) -> AbstractContextManager[object]: ...


class _Client(Protocol):
    def start_session(self) -> _Session: ...


class MongoSubjectRoles:
    """Grant one role with a conditional, revision-fenced update.

    The condition lives in the query, not in application code, so two concurrent
    runs cannot both observe an absent role and both add it. Either the filter
    matches and the role is added exactly once, or nothing is written at all.
    """

    def __init__(
        self,
        database: _Database,
        *,
        tenant_id: str,
        client: _Client | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._client = cast(
            _Client | None,
            client if client is not None else getattr(database, "client", None),
        )
        self._tenant_id = require_tenant_id(tenant_id)
        self._clock = clock or _utc_now

    def grant_role_if_absent(
        self,
        *,
        tenant_id: str,
        subject_id: str,
        role: str,
        blocked_by: tuple[str, ...],
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> SubjectRoleGrant:
        try:
            return self._grant_role_if_absent(
                tenant_id=tenant_id,
                subject_id=subject_id,
                role=role,
                blocked_by=blocked_by,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                command_fingerprint=command_fingerprint,
                deadline_at=deadline_at,
                now=now,
            )
        except Exception as exc:
            _raise_if_transient(exc, operation="role-grant")
            raise

    def _grant_role_if_absent(
        self,
        *,
        tenant_id: str,
        subject_id: str,
        role: str,
        blocked_by: tuple[str, ...],
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> SubjectRoleGrant:
        scope = require_tenant_id(tenant_id)
        if scope != self._tenant_id:
            raise RepositoryContractError("role grant crossed the repository tenant scope")
        safe_subject = require_opaque_lookup_id(subject_id, field_name="subject_id")
        safe_role = _require_role(role)
        blocking = tuple(_require_role(item) for item in blocked_by)
        safe_key = require_opaque_lookup_id(idempotency_key, field_name="idempotency_key")
        safe_command_fingerprint = _require_fingerprint(
            command_fingerprint,
            field_name="command_fingerprint",
        )
        observed_at = _require_aware_datetime(now, field_name="now")
        deadline = _require_aware_datetime(deadline_at, field_name="deadline_at")
        expected = _require_revision(expected_revision, field_name="expected_revision")
        content_fingerprint = subject_role_grant_content_fingerprint(
            tenant_id=self._tenant_id,
            subject_id=safe_subject,
            role=safe_role,
            blocked_by=blocking,
            expected_revision=expected,
            command_fingerprint=safe_command_fingerprint,
        )
        existing = self._load_mutation(safe_key)
        if existing is not None:
            return self._exact_replay(
                existing,
                subject_id=safe_subject,
                idempotency_key=safe_key,
                content_fingerprint=content_fingerprint,
                expected_revision=expected,
                deadline_at=deadline,
            )
        applied: SubjectRoleGrant | None = None
        try:
            with _mutation_client(
                self._database, self._client
            ).start_session() as session, session.start_transaction():
                self._database[_ACTION_MUTATIONS].insert_one(
                    _mutation_document(
                        tenant_id=self._tenant_id,
                        idempotency_key=safe_key,
                        mutation_kind="subject_role_grant",
                        target_id=safe_subject,
                        content_fingerprint=content_fingerprint,
                        before_revision=expected,
                        after_revision=expected + 1,
                        committed_at=observed_at,
                    ),
                    session=session,
                )
                write_at = _authoritative_now(self._clock, not_before=observed_at)
                _require_new_mutation_before_deadline(write_at, deadline)
                claimed = self._database[_ACTION_MUTATIONS].find_one_and_update(
                    {
                        "_id": _mutation_id(self._tenant_id, safe_key),
                        "tenant_id": self._tenant_id,
                        "idempotency_key": safe_key,
                        "content_fingerprint": content_fingerprint,
                    },
                    {"$set": {"committed_at": write_at}},
                    return_document=True,
                    session=session,
                )
                if claimed is None:
                    raise MongoMutationError("role-grant claim disappeared inside transaction")
                updated = self._database[_USERS].find_one_and_update(
                    tenant_filter(
                        self._tenant_id,
                        {
                            "user_id": safe_subject,
                            "is_active": True,
                            "revision": expected,
                            "roles": {"$nin": list(blocking)},
                        },
                    ),
                    {
                        "$addToSet": {"roles": safe_role},
                        "$inc": {"revision": 1},
                        "$set": {"updated_at": write_at},
                    },
                    return_document=True,
                    session=session,
                )
                if updated is None:
                    raise _MutationNotApplied
                after_revision = _revision_of(updated)
                if after_revision != expected + 1:
                    raise MongoMutationError(
                        "role grant did not advance the exact expected revision"
                    )
                _require_new_mutation_before_deadline(
                    _authoritative_now(self._clock, not_before=write_at),
                    deadline,
                )
                applied = SubjectRoleGrant(
                    tenant_id=self._tenant_id,
                    subject_id=safe_subject,
                    granted=True,
                    before_revision=expected,
                    after_revision=after_revision,
                    committed_at=write_at,
                )
        except _MutationNotApplied:
            pass
        except Exception as exc:
            if _is_transient_transaction_error(exc):
                raced = self._load_mutation(safe_key)
                if raced is None:
                    raise MutationTransientError(
                        "role-grant transaction conflicted and must be retried"
                    ) from exc
                return self._exact_replay(
                    raced,
                    subject_id=safe_subject,
                    idempotency_key=safe_key,
                    content_fingerprint=content_fingerprint,
                    expected_revision=expected,
                    deadline_at=deadline,
                )
            if not _is_duplicate_key_error(exc):
                raise
            raced = self._load_mutation(safe_key)
            if raced is None:
                raise
            return self._exact_replay(
                raced,
                subject_id=safe_subject,
                idempotency_key=safe_key,
                content_fingerprint=content_fingerprint,
                expected_revision=expected,
                deadline_at=deadline,
            )
        if applied is not None:
            return applied
        raced = self._load_mutation(safe_key)
        if raced is not None:
            return self._exact_replay(
                raced,
                subject_id=safe_subject,
                idempotency_key=safe_key,
                content_fingerprint=content_fingerprint,
                expected_revision=expected,
                deadline_at=deadline,
            )

        current = self._database[_USERS].find_one(
            tenant_filter(self._tenant_id, {"user_id": safe_subject})
        )
        if current is None:
            raise MongoMutationError("commanded subject does not exist")
        revision = _revision_of(current)
        roles = _roles_of(current)
        return SubjectRoleGrant(
            tenant_id=self._tenant_id,
            subject_id=safe_subject,
            granted=False,
            before_revision=revision,
            after_revision=revision,
            blocking_roles=tuple(item for item in blocking if item in roles),
        )

    def _load_mutation(self, idempotency_key: str) -> Mapping[str, Any] | None:
        return self._database[_ACTION_MUTATIONS].find_one(
            {"_id": _mutation_id(self._tenant_id, idempotency_key)}
        )

    def _exact_replay(
        self,
        document: Mapping[str, Any],
        *,
        subject_id: str,
        idempotency_key: str,
        content_fingerprint: str,
        expected_revision: int,
        deadline_at: datetime,
    ) -> SubjectRoleGrant:
        before, after, committed_at = _exact_mutation_replay(
            document,
            tenant_id=self._tenant_id,
            idempotency_key=idempotency_key,
            mutation_kind="subject_role_grant",
            target_id=subject_id,
            content_fingerprint=content_fingerprint,
        )
        if (
            before != expected_revision
            or after != expected_revision + 1
            or committed_at > deadline_at
        ):
            raise MutationReplayConflict(
                "stored role-grant revisions contradict the exact command fence"
            )
        return SubjectRoleGrant(
            tenant_id=self._tenant_id,
            subject_id=subject_id,
            granted=True,
            before_revision=before,
            after_revision=after,
            committed_at=committed_at,
        )


class MongoOperatorHandoff:
    """Flag one conversation for an operator, once, under its revision fence."""

    def __init__(
        self,
        database: _Database,
        *,
        tenant_id: str,
        client: _Client | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._client = cast(
            _Client | None,
            client if client is not None else getattr(database, "client", None),
        )
        self._tenant_id = require_tenant_id(tenant_id)
        self._clock = clock or _utc_now

    def require_operator(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        reason_code: str,
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation:
        try:
            return self._require_operator(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                reason_code=reason_code,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                command_fingerprint=command_fingerprint,
                deadline_at=deadline_at,
                now=now,
            )
        except Exception as exc:
            _raise_if_transient(exc, operation="operator-handoff")
            raise

    def _require_operator(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        reason_code: str,
        expected_revision: int,
        idempotency_key: str,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation:
        scope = require_tenant_id(tenant_id)
        if scope != self._tenant_id:
            raise RepositoryContractError("handoff crossed the repository tenant scope")
        safe_conversation = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        safe_reason = _require_role(reason_code)
        safe_key = require_opaque_lookup_id(idempotency_key, field_name="idempotency_key")
        safe_command_fingerprint = _require_fingerprint(
            command_fingerprint,
            field_name="command_fingerprint",
        )
        observed_at = _require_aware_datetime(now, field_name="now")
        deadline = _require_aware_datetime(deadline_at, field_name="deadline_at")
        expected = _require_revision(expected_revision, field_name="expected_revision")
        content_fingerprint = operator_handoff_content_fingerprint(
            tenant_id=self._tenant_id,
            conversation_id=safe_conversation,
            reason_code=safe_reason,
            expected_revision=expected,
            command_fingerprint=safe_command_fingerprint,
        )
        existing = self._load_mutation(safe_key)
        if existing is not None:
            return self._exact_replay(
                existing,
                conversation_id=safe_conversation,
                idempotency_key=safe_key,
                content_fingerprint=content_fingerprint,
                expected_revision=expected,
                deadline_at=deadline,
            )
        applied: ConversationMutation | None = None
        try:
            with _mutation_client(
                self._database, self._client
            ).start_session() as session, session.start_transaction():
                self._database[_ACTION_MUTATIONS].insert_one(
                    _mutation_document(
                        tenant_id=self._tenant_id,
                        idempotency_key=safe_key,
                        mutation_kind="operator_handoff",
                        target_id=safe_conversation,
                        content_fingerprint=content_fingerprint,
                        before_revision=expected,
                        after_revision=expected + 1,
                        committed_at=observed_at,
                    ),
                    session=session,
                )
                write_at = _authoritative_now(self._clock, not_before=observed_at)
                _require_new_mutation_before_deadline(write_at, deadline)
                claimed = self._database[_ACTION_MUTATIONS].find_one_and_update(
                    {
                        "_id": _mutation_id(self._tenant_id, safe_key),
                        "tenant_id": self._tenant_id,
                        "idempotency_key": safe_key,
                        "content_fingerprint": content_fingerprint,
                    },
                    {"$set": {"committed_at": write_at}},
                    return_document=True,
                    session=session,
                )
                if claimed is None:
                    raise MongoMutationError("handoff claim disappeared inside transaction")
                updated = self._database[_CONVERSATIONS].find_one_and_update(
                    tenant_filter(
                        self._tenant_id,
                        {
                            "conversation_id": safe_conversation,
                            "revision": expected,
                            "requires_operator": False,
                        },
                    ),
                    {
                        "$set": {
                            "requires_operator": True,
                            "operator_required_at": write_at,
                            "updated_at": write_at,
                        },
                        "$inc": {"revision": 1},
                    },
                    return_document=True,
                    session=session,
                )
                if updated is None:
                    raise _MutationNotApplied
                after_revision = _revision_of(updated)
                if after_revision != expected + 1:
                    raise MongoMutationError(
                        "operator handoff did not advance the exact expected revision"
                    )
                _require_new_mutation_before_deadline(
                    _authoritative_now(self._clock, not_before=write_at),
                    deadline,
                )
                applied = ConversationMutation(
                    tenant_id=self._tenant_id,
                    conversation_id=safe_conversation,
                    applied=True,
                    before_revision=expected,
                    after_revision=after_revision,
                    committed_at=write_at,
                )
        except _MutationNotApplied:
            pass
        except Exception as exc:
            if _is_transient_transaction_error(exc):
                raced = self._load_mutation(safe_key)
                if raced is None:
                    raise MutationTransientError(
                        "operator-handoff transaction conflicted and must be retried"
                    ) from exc
                return self._exact_replay(
                    raced,
                    conversation_id=safe_conversation,
                    idempotency_key=safe_key,
                    content_fingerprint=content_fingerprint,
                    expected_revision=expected,
                    deadline_at=deadline,
                )
            if not _is_duplicate_key_error(exc):
                raise
            raced = self._load_mutation(safe_key)
            if raced is None:
                raise
            return self._exact_replay(
                raced,
                conversation_id=safe_conversation,
                idempotency_key=safe_key,
                content_fingerprint=content_fingerprint,
                expected_revision=expected,
                deadline_at=deadline,
            )
        if applied is not None:
            return applied
        raced = self._load_mutation(safe_key)
        if raced is not None:
            return self._exact_replay(
                raced,
                conversation_id=safe_conversation,
                idempotency_key=safe_key,
                content_fingerprint=content_fingerprint,
                expected_revision=expected,
                deadline_at=deadline,
            )
        return self._unchanged(safe_conversation)

    def _load_mutation(self, idempotency_key: str) -> Mapping[str, Any] | None:
        return self._database[_ACTION_MUTATIONS].find_one(
            {"_id": _mutation_id(self._tenant_id, idempotency_key)}
        )

    def _exact_replay(
        self,
        document: Mapping[str, Any],
        *,
        conversation_id: str,
        idempotency_key: str,
        content_fingerprint: str,
        expected_revision: int,
        deadline_at: datetime,
    ) -> ConversationMutation:
        before, after, committed_at = _exact_mutation_replay(
            document,
            tenant_id=self._tenant_id,
            idempotency_key=idempotency_key,
            mutation_kind="operator_handoff",
            target_id=conversation_id,
            content_fingerprint=content_fingerprint,
        )
        if (
            before != expected_revision
            or after != expected_revision + 1
            or committed_at > deadline_at
        ):
            raise MutationReplayConflict(
                "stored operator-handoff revisions contradict the exact command fence"
            )
        return ConversationMutation(
            tenant_id=self._tenant_id,
            conversation_id=conversation_id,
            applied=True,
            before_revision=before,
            after_revision=after,
            committed_at=committed_at,
        )

    def _unchanged(self, conversation_id: str) -> ConversationMutation:
        current = self._database[_CONVERSATIONS].find_one(
            tenant_filter(self._tenant_id, {"conversation_id": conversation_id})
        )
        if current is None:
            raise MongoMutationError("commanded conversation does not exist")
        revision = _revision_of(current)
        return ConversationMutation(
            tenant_id=self._tenant_id,
            conversation_id=conversation_id,
            applied=False,
            before_revision=revision,
            after_revision=revision,
        )


class MongoReplyStore:
    """Append one outbound reply after a committed minimum revision.

    Delivery is allowed after newer inbound messages: its command fence is the
    minimum revision that the parent receipt committed, not an exact CAS. The
    message id is derived from the tenant-scoped idempotency key, so the same key
    cannot be rebound to another conversation or payload. Exact replay returns
    the original mutation revisions and sequence, allowing the executor to
    recreate the same completed receipt after a process crash.
    """

    def __init__(
        self,
        client: _Client,
        database: _Database,
        *,
        tenant_id: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)
        self._clock = clock or _utc_now

    def store_reply(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        idempotency_key: str,
        language: str,
        text: str,
        expected_revision: int,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation:
        try:
            return self._store_reply(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                idempotency_key=idempotency_key,
                language=language,
                text=text,
                expected_revision=expected_revision,
                command_fingerprint=command_fingerprint,
                deadline_at=deadline_at,
                now=now,
            )
        except Exception as exc:
            _raise_if_transient(exc, operation="reply-store")
            raise

    def _store_reply(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        idempotency_key: str,
        language: str,
        text: str,
        expected_revision: int,
        command_fingerprint: str,
        deadline_at: datetime,
        now: datetime,
    ) -> ConversationMutation:
        scope = require_tenant_id(tenant_id)
        if scope != self._tenant_id:
            raise RepositoryContractError("reply crossed the repository tenant scope")
        safe_conversation = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        safe_key = require_opaque_lookup_id(idempotency_key, field_name="idempotency_key")
        safe_language = _require_language(language)
        safe_text = _require_reply_text(text)
        safe_command_fingerprint = _require_fingerprint(
            command_fingerprint,
            field_name="command_fingerprint",
        )
        observed_at = _require_aware_datetime(now, field_name="now")
        deadline = _require_aware_datetime(deadline_at, field_name="deadline_at")
        expected = _require_revision(expected_revision, field_name="expected_revision")
        if expected < 1:
            raise RepositoryContractError("expected_revision must be at least one")
        content_fingerprint = reply_content_fingerprint(
            language=safe_language,
            text=safe_text,
            command_fingerprint=safe_command_fingerprint,
            deadline_at=deadline,
        )
        message_id = "message-reply-" + fingerprint_text("\x1f".join((self._tenant_id, safe_key)))

        mutation = self._load_mutation(safe_key)
        if mutation is not None:
            return self._replay_mutation(
                mutation,
                conversation_id=safe_conversation,
                message_id=message_id,
                idempotency_key=safe_key,
                language=safe_language,
                text=safe_text,
                content_fingerprint=content_fingerprint,
                minimum_revision=expected,
                deadline_at=deadline,
            )
        existing = self._database[_MESSAGES].find_one(
            tenant_filter(self._tenant_id, {"message_id": message_id})
        )
        if existing is not None:
            return self._exact_replay(
                existing,
                conversation_id=safe_conversation,
                message_id=message_id,
                idempotency_key=safe_key,
                language=safe_language,
                text=safe_text,
                content_fingerprint=content_fingerprint,
                minimum_revision=expected,
                deadline_at=deadline,
            )

        applied: ConversationMutation | None = None
        try:
            with self._client.start_session() as session, session.start_transaction():
                self._database[_ACTION_MUTATIONS].insert_one(
                    _mutation_document(
                        tenant_id=self._tenant_id,
                        idempotency_key=safe_key,
                        mutation_kind="store_reply",
                        target_id=safe_conversation,
                        content_fingerprint=content_fingerprint,
                        before_revision=expected,
                        after_revision=expected + 1,
                        committed_at=observed_at,
                    ),
                    session=session,
                )
                write_at = _authoritative_now(self._clock, not_before=observed_at)
                _require_new_mutation_before_deadline(write_at, deadline)
                updated = self._database[_CONVERSATIONS].find_one_and_update(
                    tenant_filter(
                        self._tenant_id,
                        {
                            "conversation_id": safe_conversation,
                            "revision": {"$gte": expected},
                        },
                    ),
                    {
                        "$inc": {"revision": 1, "last_message_sequence": 1},
                        "$set": {"updated_at": write_at},
                    },
                    return_document=True,
                    session=session,
                )
                if updated is None:
                    raise _MutationNotApplied
                after_revision = _revision_of(updated)
                before_revision = after_revision - 1
                sequence = _sequence_of(updated)
                finalized = self._database[_ACTION_MUTATIONS].find_one_and_update(
                    {
                        "_id": _mutation_id(self._tenant_id, safe_key),
                        "tenant_id": self._tenant_id,
                        "idempotency_key": safe_key,
                        "mutation_kind": "store_reply",
                        "content_fingerprint": content_fingerprint,
                    },
                    {
                        "$set": {
                            "before_revision": before_revision,
                            "after_revision": after_revision,
                            "committed_at": write_at,
                        }
                    },
                    return_document=True,
                    session=session,
                )
                if finalized is None:
                    raise MongoMutationError("reply mutation claim disappeared inside transaction")
                self._database[_MESSAGES].insert_one(
                    {
                        "tenant_id": self._tenant_id,
                        "message_id": message_id,
                        "conversation_id": safe_conversation,
                        "user_id": _user_id_of(updated),
                        "sequence": sequence,
                        "direction": MessageDirection.OUTBOUND.value,
                        "text": safe_text,
                        "language": safe_language,
                        "created_at": write_at,
                        _DELIVERY_PROVENANCE: {
                            "schema_version": _DELIVERY_SCHEMA_VERSION,
                            "idempotency_key": safe_key,
                            "content_fingerprint": content_fingerprint,
                            "minimum_conversation_revision": expected,
                            "before_conversation_revision": before_revision,
                            "after_conversation_revision": after_revision,
                        },
                    },
                    session=session,
                )
                _require_new_mutation_before_deadline(
                    _authoritative_now(self._clock, not_before=write_at),
                    deadline,
                )
                applied = ConversationMutation(
                    tenant_id=self._tenant_id,
                    conversation_id=safe_conversation,
                    applied=True,
                    before_revision=before_revision,
                    after_revision=after_revision,
                    message_id=message_id,
                    sequence=sequence,
                    committed_at=write_at,
                )
        except _MutationNotApplied:
            return self._unchanged(safe_conversation)
        except Exception as exc:
            if _is_transient_transaction_error(exc):
                raced = self._load_mutation(safe_key)
                if raced is None:
                    raise MutationTransientError(
                        "reply transaction conflicted and must be retried"
                    ) from exc
                return self._replay_mutation(
                    raced,
                    conversation_id=safe_conversation,
                    message_id=message_id,
                    idempotency_key=safe_key,
                    language=safe_language,
                    text=safe_text,
                    content_fingerprint=content_fingerprint,
                    minimum_revision=expected,
                    deadline_at=deadline,
                )
            if not _is_duplicate_key_error(exc):
                raise
            raced = self._load_mutation(safe_key)
            if raced is None:
                raise
            return self._replay_mutation(
                raced,
                conversation_id=safe_conversation,
                message_id=message_id,
                idempotency_key=safe_key,
                language=safe_language,
                text=safe_text,
                content_fingerprint=content_fingerprint,
                minimum_revision=expected,
                deadline_at=deadline,
            )
        if applied is None:
            raise MongoMutationError("reply transaction produced no exact outcome")
        return applied

    def _load_mutation(self, idempotency_key: str) -> Mapping[str, Any] | None:
        return self._database[_ACTION_MUTATIONS].find_one(
            {"_id": _mutation_id(self._tenant_id, idempotency_key)}
        )

    def _replay_mutation(
        self,
        document: Mapping[str, Any],
        *,
        conversation_id: str,
        message_id: str,
        idempotency_key: str,
        language: str,
        text: str,
        content_fingerprint: str,
        minimum_revision: int,
        deadline_at: datetime,
    ) -> ConversationMutation:
        try:
            before, after, committed_at = _exact_mutation_replay(
                document,
                tenant_id=self._tenant_id,
                idempotency_key=idempotency_key,
                mutation_kind="store_reply",
                target_id=conversation_id,
                content_fingerprint=content_fingerprint,
            )
        except MutationReplayConflict as exc:
            raise ReplyReplayConflict(
                "delivery idempotency key is already bound to another command"
            ) from exc
        if before < minimum_revision or committed_at > deadline_at:
            raise ReplyReplayConflict("stored reply mutation contradicts its command fence")
        message = self._database[_MESSAGES].find_one(
            tenant_filter(self._tenant_id, {"message_id": message_id})
        )
        if message is None:
            raise ReplyReplayConflict("stored reply mutation has no atomic message")
        replayed = self._exact_replay(
            message,
            conversation_id=conversation_id,
            message_id=message_id,
            idempotency_key=idempotency_key,
            language=language,
            text=text,
            content_fingerprint=content_fingerprint,
            minimum_revision=minimum_revision,
            deadline_at=deadline_at,
        )
        if (
            replayed.before_revision != before
            or replayed.after_revision != after
            or replayed.committed_at != committed_at
        ):
            raise ReplyReplayConflict("reply mutation and message provenance disagree")
        return replayed

    def _exact_replay(
        self,
        document: Mapping[str, Any],
        *,
        conversation_id: str,
        message_id: str,
        idempotency_key: str,
        language: str,
        text: str,
        content_fingerprint: str,
        minimum_revision: int,
        deadline_at: datetime,
    ) -> ConversationMutation:
        provenance = document.get(_DELIVERY_PROVENANCE)
        if (
            document.get("tenant_id") != self._tenant_id
            or document.get("message_id") != message_id
            or document.get("conversation_id") != conversation_id
            or document.get("direction") != MessageDirection.OUTBOUND.value
            or document.get("language") != language
            or document.get("text") != text
            or not isinstance(provenance, Mapping)
            or set(provenance) != _PROVENANCE_FIELDS
        ):
            raise ReplyReplayConflict("delivery idempotency key is already bound to another reply")
        stored_minimum = _stored_positive_int(
            provenance.get("minimum_conversation_revision"),
            field_name="delivery minimum revision",
        )
        if (
            provenance.get("schema_version") != _DELIVERY_SCHEMA_VERSION
            or provenance.get("idempotency_key") != idempotency_key
            or provenance.get("content_fingerprint") != content_fingerprint
            or stored_minimum != minimum_revision
        ):
            raise ReplyReplayConflict("delivery idempotency key is already bound to another reply")
        before_revision = _stored_positive_int(
            provenance.get("before_conversation_revision"),
            field_name="delivery before revision",
        )
        after_revision = _stored_positive_int(
            provenance.get("after_conversation_revision"),
            field_name="delivery after revision",
        )
        sequence = _stored_positive_int(document.get("sequence"), field_name="reply sequence")
        try:
            committed_at = _require_aware_datetime(
                document.get("created_at"),
                field_name="reply created_at",
            )
        except ValueError as exc:
            raise ReplyReplayConflict("stored delivery commit time is malformed") from exc
        if before_revision < minimum_revision or after_revision != before_revision + 1:
            raise ReplyReplayConflict("stored delivery revisions contradict their provenance")
        if committed_at > deadline_at:
            raise ReplyReplayConflict("stored delivery was committed after its command deadline")
        current = self._database[_CONVERSATIONS].find_one(
            tenant_filter(self._tenant_id, {"conversation_id": conversation_id})
        )
        if current is None:
            raise MongoMutationError("commanded conversation does not exist")
        if _revision_of(current) < after_revision or _sequence_of(current) < sequence:
            raise MongoMutationError("stored reply is ahead of its conversation state")
        return ConversationMutation(
            tenant_id=self._tenant_id,
            conversation_id=conversation_id,
            applied=True,
            before_revision=before_revision,
            after_revision=after_revision,
            message_id=message_id,
            sequence=sequence,
            committed_at=committed_at,
        )

    def _unchanged(self, conversation_id: str) -> ConversationMutation:
        current = self._database[_CONVERSATIONS].find_one(
            tenant_filter(self._tenant_id, {"conversation_id": conversation_id})
        )
        if current is None:
            raise MongoMutationError("commanded conversation does not exist")
        revision = _revision_of(current)
        return ConversationMutation(
            tenant_id=self._tenant_id,
            conversation_id=conversation_id,
            applied=False,
            before_revision=revision,
            after_revision=revision,
        )


def _mutation_client(database: _Database, client: _Client | None) -> _Client:
    candidate: object = client if client is not None else getattr(database, "client", None)
    if candidate is None or not callable(getattr(candidate, "start_session", None)):
        raise RepositoryContractError(
            "business mutation persistence requires a transaction-capable Mongo client"
        )
    return cast(_Client, candidate)


def _mutation_id(tenant_id: str, idempotency_key: str) -> str:
    return "action-mutation-" + fingerprint_text(
        "\x1f".join((tenant_id, idempotency_key))
    )


def _mutation_document(
    *,
    tenant_id: str,
    idempotency_key: str,
    mutation_kind: str,
    target_id: str,
    content_fingerprint: str,
    before_revision: int,
    after_revision: int,
    committed_at: datetime,
) -> dict[str, object]:
    return {
        "_id": _mutation_id(tenant_id, idempotency_key),
        "schema_version": _MUTATION_SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "idempotency_key": idempotency_key,
        "mutation_kind": mutation_kind,
        "target_id": target_id,
        "content_fingerprint": content_fingerprint,
        "before_revision": before_revision,
        "after_revision": after_revision,
        "committed_at": committed_at,
    }


def _exact_mutation_replay(
    document: Mapping[str, Any],
    *,
    tenant_id: str,
    idempotency_key: str,
    mutation_kind: str,
    target_id: str,
    content_fingerprint: str,
) -> tuple[int, int, datetime]:
    if (
        document.get("_id") != _mutation_id(tenant_id, idempotency_key)
        or set(document) - {"_id"} != _MUTATION_FIELDS
        or document.get("schema_version") != _MUTATION_SCHEMA_VERSION
        or document.get("tenant_id") != tenant_id
        or document.get("idempotency_key") != idempotency_key
        or document.get("mutation_kind") != mutation_kind
        or document.get("target_id") != target_id
        or document.get("content_fingerprint") != content_fingerprint
    ):
        raise MutationReplayConflict(
            "mutation idempotency key is already bound to another payload"
        )
    before = _stored_mutation_revision(
        document.get("before_revision"),
        field_name="mutation before revision",
    )
    after = _stored_mutation_revision(
        document.get("after_revision"),
        field_name="mutation after revision",
    )
    committed_at = document.get("committed_at")
    if (
        after != before + 1
        or not isinstance(committed_at, datetime)
        or committed_at.tzinfo is None
        or committed_at.utcoffset() is None
    ):
        raise MutationReplayConflict("stored mutation outcome is malformed")
    return before, after, committed_at


def _stored_mutation_revision(value: object, *, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise MutationReplayConflict(f"stored {field_name} is invalid")
    return value


def _require_role(value: object) -> str:
    if type(value) is not str:
        raise RepositoryContractError("role must be a string")
    normalized = value.strip()
    if not 1 <= len(normalized) <= 120:
        raise RepositoryContractError("role must be a bounded string")
    return normalized


def _require_language(value: object) -> str:
    if type(value) is not str or _LANGUAGE.fullmatch(value) is None:
        raise RepositoryContractError("reply language must be a bounded language code")
    return value


def _require_reply_text(value: object) -> str:
    if type(value) is not str or not 1 <= len(value) <= 8_000:
        raise RepositoryContractError("reply text must contain 1 to 8000 characters")
    return value


def _require_fingerprint(value: object, *, field_name: str) -> str:
    if type(value) is not str or _FINGERPRINT.fullmatch(value) is None:
        raise RepositoryContractError(f"{field_name} must be a canonical fingerprint")
    return value


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _authoritative_now(
    clock: Callable[[], datetime],
    *,
    not_before: datetime,
) -> datetime:
    observed = _require_aware_datetime(
        clock(),
        field_name="authoritative mutation clock",
    ).astimezone(UTC)
    floor = _require_aware_datetime(
        not_before,
        field_name="authoritative mutation clock floor",
    ).astimezone(UTC)
    authoritative = max(observed, floor)
    # MongoDB persists BSON datetimes at millisecond precision.  The same
    # authoritative instant also becomes the Receipt timestamp and is stored
    # as canonical JSON on the run, so letting the driver truncate it would
    # make those two durable representations contradict each other.  Round
    # forward before the mutation is written: the persisted instant can never
    # predate either the worker observation or the mutation clock.
    remainder = authoritative.microsecond % 1_000
    if remainder == 0:
        return authoritative
    return authoritative + timedelta(microseconds=1_000 - remainder)


def _raise_if_transient(exc: Exception, *, operation: str) -> None:
    if _is_transient_transaction_error(exc) and not isinstance(
        exc,
        MutationTransientError,
    ):
        raise MutationTransientError(
            f"{operation} storage operation conflicted and must be retried"
        ) from exc


def _require_new_mutation_before_deadline(now: datetime, deadline_at: datetime) -> None:
    if now > deadline_at:
        raise MutationDeadlineExpired(
            "new business mutation is forbidden after its command deadline"
        )


def _require_revision(value: object, *, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RepositoryContractError(f"{field_name} must be a non-negative integer")
    return value


def _require_aware_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime")
    return value


def _revision_of(document: Mapping[str, Any]) -> int:
    revision = document.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        raise MongoMutationError("stored record has no usable revision")
    return revision


def _sequence_of(document: Mapping[str, Any]) -> int:
    sequence = document.get("last_message_sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise MongoMutationError("stored conversation has no usable message sequence")
    return sequence


def _user_id_of(document: Mapping[str, Any]) -> str:
    user_id = document.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        raise MongoMutationError("stored conversation has no owner")
    return user_id


def _roles_of(document: Mapping[str, Any]) -> tuple[str, ...]:
    roles = document.get("roles")
    if roles is None:
        return ()
    if not isinstance(roles, (list, tuple)):
        raise MongoMutationError("stored roles must be an array")
    return tuple(str(item) for item in roles)


def _stored_positive_int(value: object, *, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ReplyReplayConflict(f"stored {field_name} is invalid")
    return value


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000


def _is_transient_transaction_error(exc: Exception) -> bool:
    has_label = getattr(exc, "has_error_label", None)
    if callable(has_label):
        if bool(has_label("TransientTransactionError")):
            return True
        if bool(has_label("UnknownTransactionCommitResult")):
            return True
    return getattr(exc, "code", None) in {112, 244, 251}
