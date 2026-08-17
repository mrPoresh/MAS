from __future__ import annotations

from decimal import Decimal
from itertools import islice
from typing import Any, Protocol, cast

from pydantic import ValidationError

from .errors import (
    DuplicateUserEmail,
    DuplicateUserId,
    InactiveUser,
    InvalidLookupKey,
    MongoDriverUnavailable,
    RepositoryContractError,
    UserNotFound,
)
from .identity import (
    UserRecord,
    UserRecordPage,
    normalize_email,
    user_document_payload,
    user_from_document,
)
from .tenant import (
    assert_tenant_scope,
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)


class _Collection(Protocol):
    def create_index(self, keys: list[tuple[str, int]], **kwargs: object) -> object: ...

    def insert_one(self, document: dict[str, object]) -> object: ...

    def find(self, query: dict[str, object], **kwargs: object) -> Any: ...


class MongoUserIdentityRepository:
    """PyMongo-compatible adapter with mandatory compound tenant keys."""

    def __init__(
        self,
        collection: _Collection,
        *,
        tenant_id: str,
        client: object | None = None,
    ) -> None:
        self._collection = collection
        self._tenant_id = require_tenant_id(tenant_id)
        self._client = client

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
        collection: str = "users",
    ) -> MongoUserIdentityRepository:
        scoped_tenant_id = require_tenant_id(tenant_id)
        try:
            from pymongo import MongoClient
        except (ImportError, ModuleNotFoundError) as exc:
            raise MongoDriverUnavailable() from exc

        client: MongoClient[dict[str, Any]] = MongoClient(uri, tz_aware=True)
        return cls(
            cast(_Collection, client[database][collection]),
            tenant_id=scoped_tenant_id,
            client=client,
        )

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

    def ensure_indexes(self) -> None:
        self._collection.create_index(
            [("tenant_id", 1), ("user_id", 1)],
            name="uq_users_tenant_user",
            unique=True,
        )
        self._collection.create_index(
            [("tenant_id", 1), ("email_normalized", 1)],
            name="uq_users_tenant_email",
            unique=True,
        )
        self._collection.create_index(
            [("tenant_id", 1), ("is_active", 1)],
            name="ix_users_tenant_active",
        )
        self._collection.create_index(
            [("tenant_id", 1), ("roles", 1)],
            name="ix_users_tenant_roles",
        )

    def create(self, user: UserRecord) -> UserRecord:
        if not isinstance(user, UserRecord):
            raise RepositoryContractError("create requires a strict UserRecord")
        tenant_id = self._tenant_id
        assert_tenant_scope(tenant_id, user.tenant_id)
        document = _encode_document(user_document_payload(user))
        document["_id"] = {"tenant_id": tenant_id, "user_id": user.user_id}
        try:
            self._collection.insert_one(document)
        except Exception as exc:
            if _is_duplicate_key_error(exc):
                email_matches = self._find_at_most_two(
                    tenant_filter(tenant_id, {"email_normalized": user.email})
                )
                if email_matches:
                    raise DuplicateUserEmail(tenant_id, user.email) from exc
                raise DuplicateUserId(tenant_id, user.user_id) from exc
            raise
        return user

    def get_active_by_id(self, user_id: str) -> UserRecord:
        scoped_tenant_id = self._tenant_id
        safe_user_id = require_opaque_lookup_id(user_id, field_name="user_id")
        matches = self._find_at_most_two(
            tenant_filter(scoped_tenant_id, {"user_id": safe_user_id})
        )
        if not matches:
            raise UserNotFound(scoped_tenant_id, "user_id", safe_user_id)
        if len(matches) > 1:
            raise DuplicateUserId(scoped_tenant_id, safe_user_id)
        return self._active_record(scoped_tenant_id, matches[0])

    def get_active_by_email(self, email: str) -> UserRecord:
        scoped_tenant_id = self._tenant_id
        try:
            normalized_email = normalize_email(email)
        except ValueError as exc:
            raise InvalidLookupKey("email") from exc
        matches = self._find_at_most_two(
            tenant_filter(scoped_tenant_id, {"email_normalized": normalized_email})
        )
        if not matches:
            raise UserNotFound(scoped_tenant_id, "email", normalized_email)
        if len(matches) > 1:
            raise DuplicateUserEmail(scoped_tenant_id, normalized_email)
        return self._active_record(scoped_tenant_id, matches[0])

    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        """List active and inactive users using a bounded, stable keyset."""

        if type(limit) is not int or not 1 <= limit <= 100:
            raise InvalidLookupKey("limit")
        query = tenant_filter(self._tenant_id)
        if after_user_id is not None:
            safe_cursor = require_opaque_lookup_id(
                after_user_id,
                field_name="after_user_id",
            )
            # The caller supplies only a validated scalar. The adapter owns the
            # Mongo operator and retains the mandatory tenant fence.
            query["user_id"] = {"$gt": safe_cursor}

        cursor = self._collection.find(
            query,
            sort=[("user_id", 1)],
            limit=limit + 1,
        )
        documents = list(islice(cursor, limit + 1))
        try:
            records = tuple(
                self._record(self._tenant_id, document) for document in documents
            )
            has_more = len(records) > limit
            items = records[:limit]
            return UserRecordPage(
                tenant_id=self._tenant_id,
                items=items,
                next_after_user_id=items[-1].user_id if has_more else None,
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored user page is invalid") from exc

    def _find_at_most_two(self, query: dict[str, object]) -> list[dict[str, object]]:
        return list(self._collection.find(query, limit=2))

    @staticmethod
    def _record(tenant_id: str, document: dict[str, object]) -> UserRecord:
        try:
            record = user_from_document(_decode_document(document))
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored user document is invalid") from exc
        assert_tenant_scope(tenant_id, record.tenant_id)
        return record

    @classmethod
    def _active_record(cls, tenant_id: str, document: dict[str, object]) -> UserRecord:
        record = cls._record(tenant_id, document)
        if not record.is_active:
            raise InactiveUser(tenant_id, record.user_id)
        return record


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000 or type(exc).__name__ == "DuplicateKeyError"


def _encode_document(payload: dict[str, object]) -> dict[str, object]:
    document = dict(payload)
    document["turnover"] = _encode_decimal(document["turnover"])
    document["total_deposit"] = _encode_decimal(document["total_deposit"])
    return document


def _decode_document(payload: dict[str, object]) -> dict[str, object]:
    document = dict(payload)
    for field in ("turnover", "total_deposit"):
        value = document.get(field)
        to_decimal = getattr(value, "to_decimal", None)
        if callable(to_decimal):
            document[field] = to_decimal()
    return document


def _encode_decimal(value: object) -> object:
    if not isinstance(value, Decimal):
        return value
    try:
        from bson.decimal128 import Decimal128
    except (ImportError, ModuleNotFoundError):
        # A collection double can persist Decimal directly. A real PyMongo
        # collection brings bson.Decimal128 with the optional mongo extra.
        return value
    return Decimal128(value)
