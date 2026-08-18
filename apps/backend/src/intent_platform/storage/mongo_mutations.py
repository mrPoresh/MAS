from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Protocol

from intent_platform.application.action_executors import (
    ConversationMutation,
    SubjectRoleGrant,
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


class MongoMutationError(RuntimeError):
    """A revision-fenced write could not be completed safely."""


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

    def __init__(self, database: _Database, *, tenant_id: str) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    def grant_role_if_absent(
        self,
        *,
        tenant_id: str,
        subject_id: str,
        role: str,
        blocked_by: tuple[str, ...],
        expected_revision: int,
        now: datetime,
    ) -> SubjectRoleGrant:
        scope = require_tenant_id(tenant_id)
        if scope != self._tenant_id:
            raise RepositoryContractError("role grant crossed the repository tenant scope")
        safe_subject = require_opaque_lookup_id(subject_id, field_name="subject_id")
        safe_role = _require_role(role)
        blocking = tuple(_require_role(item) for item in blocked_by)
        observed_at = _require_aware_datetime(now, field_name="now")
        expected = _require_revision(expected_revision, field_name="expected_revision")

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
                "$set": {"updated_at": observed_at},
            },
            return_document=True,
        )
        if updated is not None:
            return SubjectRoleGrant(
                tenant_id=self._tenant_id,
                subject_id=safe_subject,
                granted=True,
                before_revision=expected,
                after_revision=_revision_of(updated),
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


class MongoOperatorHandoff:
    """Flag one conversation for an operator, once, under its revision fence."""

    def __init__(self, database: _Database, *, tenant_id: str) -> None:
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    def require_operator(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        reason_code: str,
        expected_revision: int,
        now: datetime,
    ) -> ConversationMutation:
        scope = require_tenant_id(tenant_id)
        if scope != self._tenant_id:
            raise RepositoryContractError("handoff crossed the repository tenant scope")
        safe_conversation = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        observed_at = _require_aware_datetime(now, field_name="now")
        expected = _require_revision(expected_revision, field_name="expected_revision")
        _require_role(reason_code)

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
                    "operator_required_at": observed_at,
                    "updated_at": observed_at,
                },
                "$inc": {"revision": 1},
            },
            return_document=True,
        )
        if updated is not None:
            return ConversationMutation(
                tenant_id=self._tenant_id,
                conversation_id=safe_conversation,
                applied=True,
                before_revision=expected,
                after_revision=_revision_of(updated),
            )
        return self._unchanged(safe_conversation)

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
    """Append one outbound reply and advance its conversation in one transaction.

    The message id is derived from the command's idempotency key, so a replay
    collides on the unique message index instead of storing a second copy.
    """

    def __init__(
        self,
        client: _Client,
        database: _Database,
        *,
        tenant_id: str,
    ) -> None:
        self._client = client
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)

    def store_reply(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        idempotency_key: str,
        language: str,
        text: str,
        expected_revision: int,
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
        observed_at = _require_aware_datetime(now, field_name="now")
        expected = _require_revision(expected_revision, field_name="expected_revision")
        message_id = "message-reply-" + fingerprint_text(
            "\x1f".join((self._tenant_id, safe_conversation, safe_key))
        )

        existing = self._database[_MESSAGES].find_one(
            tenant_filter(self._tenant_id, {"message_id": message_id})
        )
        if existing is not None:
            return self._unchanged(safe_conversation, message_id=message_id)

        with self._client.start_session() as session, session.start_transaction():
            updated = self._database[_CONVERSATIONS].find_one_and_update(
                tenant_filter(
                    self._tenant_id,
                    {"conversation_id": safe_conversation, "revision": expected},
                ),
                {
                    "$inc": {"revision": 1, "last_message_sequence": 1},
                    "$set": {"updated_at": observed_at},
                },
                return_document=True,
                session=session,
            )
            if updated is None:
                return self._unchanged(safe_conversation)
            sequence = _sequence_of(updated)
            self._database[_MESSAGES].insert_one(
                {
                    "tenant_id": self._tenant_id,
                    "message_id": message_id,
                    "conversation_id": safe_conversation,
                    "user_id": _user_id_of(updated),
                    "sequence": sequence,
                    "direction": MessageDirection.OUTBOUND.value,
                    "text": text,
                    "language": language,
                    "created_at": observed_at,
                },
                session=session,
            )
            return ConversationMutation(
                tenant_id=self._tenant_id,
                conversation_id=safe_conversation,
                applied=True,
                before_revision=expected,
                after_revision=_revision_of(updated),
                message_id=message_id,
                sequence=sequence,
            )

    def _unchanged(
        self,
        conversation_id: str,
        *,
        message_id: str | None = None,
    ) -> ConversationMutation:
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
            message_id=message_id,
            sequence=_sequence_of(current) if message_id is not None else None,
        )


def _require_role(value: object) -> str:
    if type(value) is not str:
        raise RepositoryContractError("role must be a string")
    normalized = value.strip()
    if not 1 <= len(normalized) <= 120:
        raise RepositoryContractError("role must be a bounded string")
    return normalized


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
