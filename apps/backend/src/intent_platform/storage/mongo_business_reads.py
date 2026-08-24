from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from pydantic import ValidationError

from intent_platform.storage.business_codec import (
    bonus_from_document,
    conversation_from_document,
    document_from_document,
    message_from_document,
    payout_from_document,
    promotion_from_document,
)
from intent_platform.storage.business_models import (
    BonusRecord,
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    PayoutRecord,
    PromotionRecord,
)
from intent_platform.storage.errors import (
    InvalidLookupKey,
    MongoDriverUnavailable,
    RepositoryContractError,
)
from intent_platform.storage.tenant import (
    assert_tenant_scope,
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_COUNTRY_CODE = re.compile(r"^[A-Z]{2}$")
_LANGUAGE_CODE = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")
_MAX_PROMOTIONS = 20
_MAX_BONUSES = 20
_MAX_DOCUMENTS = 20
_MAX_CONVERSATIONS = 5
_MAX_MESSAGES = 10


class _Collection(Protocol):
    def find(self, query: dict[str, object], **kwargs: object) -> Any: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class MongoBusinessReadRepository:
    """Read-only PyMongo adapter; every query is fenced by one constructor tenant."""

    def __init__(
        self,
        database: _Database,
        *,
        tenant_id: str,
        client: object | None = None,
        max_time_ms: int = 5_000,
    ) -> None:
        if type(max_time_ms) is not int or not 1 <= max_time_ms <= 30_000:
            raise ValueError("max_time_ms must be between 1 and 30000")
        self._database = database
        self._tenant_id = require_tenant_id(tenant_id)
        self._client = client
        self._max_time_ms = max_time_ms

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
    ) -> MongoBusinessReadRepository:
        if not isinstance(uri, str) or not uri.strip():
            raise ValueError("Mongo URI must be a non-empty string")
        if not isinstance(database, str) or not database.strip():
            raise ValueError("Mongo database must be a non-empty string")
        try:
            from pymongo import MongoClient
        except (ImportError, ModuleNotFoundError) as exc:
            raise MongoDriverUnavailable() from exc

        client: MongoClient[dict[str, Any]] = MongoClient(uri, tz_aware=True)
        return cls(
            cast(_Database, client[database.strip()]),
            tenant_id=tenant_id,
            client=client,
        )

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

    def eligible_promotions(
        self,
        *,
        country: str,
        language: str,
        observed_at: datetime,
        limit: int,
    ) -> tuple[PromotionRecord, ...]:
        exact_country = _require_country(country)
        exact_language = _require_language(language)
        at = _require_observed_at(observed_at)
        bounded_limit = _require_limit(limit, maximum=_MAX_PROMOTIONS)
        query = tenant_filter(
            self._tenant_id,
            {
                "enabled": True,
                "eligible_countries": exact_country,
                "presentations.language": exact_language,
                "active_from": {"$lte": at},
                "$or": [
                    {"active_until": None},
                    {"active_until": {"$gt": at}},
                ],
            },
        )
        documents = self._find(
            "promotions",
            query,
            sort=[("promotion_id", 1)],
            limit=bounded_limit,
        )
        records: tuple[PromotionRecord, ...] = tuple(
            self._decode("promotion", document, promotion_from_document)
            for document in documents
        )
        eligible: list[PromotionRecord] = []
        for record in records:
            self._assert_record_tenant(record.tenant_id)
            if (
                record.presentation_for(
                    country=exact_country,
                    language=exact_language,
                    at=at,
                )
                is None
            ):
                raise RepositoryContractError(
                    "stored promotion contradicts the exact eligibility query"
                )
            eligible.append(record)
        return tuple(sorted(eligible, key=lambda item: item.promotion_id))

    def active_bonus_catalog(
        self,
        *,
        country: str,
        limit: int,
    ) -> tuple[BonusRecord, ...]:
        """Read bounded active catalog facts; never decide user eligibility.

        The query intentionally accepts no subject or user roles.  A matching
        catalog record is authoritative metadata only; the deterministic
        verifier/policy boundary remains the sole eligibility authority.
        """

        exact_country = _require_country(country)
        bounded_limit = _require_limit(limit, maximum=_MAX_BONUSES)
        documents = self._find(
            "bonuses",
            tenant_filter(
                self._tenant_id,
                {"active": True, "country": exact_country},
            ),
            sort=[("bonus_id", 1)],
            limit=bounded_limit,
        )
        records: tuple[BonusRecord, ...] = tuple(
            self._decode("bonus", document, bonus_from_document)
            for document in documents
        )
        for record in records:
            self._assert_record_tenant(record.tenant_id)
            if not record.active or record.country != exact_country:
                raise RepositoryContractError(
                    "stored bonus contradicts the exact active catalog query"
                )
        return tuple(sorted(records, key=lambda item: item.bonus_id))

    def latest_payout(self, *, user_id: str) -> PayoutRecord | None:
        exact_user_id = require_opaque_lookup_id(user_id, field_name="user_id")
        documents = self._find(
            "payouts",
            tenant_filter(self._tenant_id, {"user_id": exact_user_id}),
            sort=[("requested_at", -1), ("payout_id", 1)],
            limit=1,
        )
        if not documents:
            return None
        record: PayoutRecord = self._decode(
            "payout", documents[0], payout_from_document
        )
        self._assert_owned_record(record.tenant_id, record.user_id, exact_user_id)
        return record

    def document_statuses(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[DocumentRecord, ...]:
        exact_user_id = require_opaque_lookup_id(user_id, field_name="user_id")
        bounded_limit = _require_limit(limit, maximum=_MAX_DOCUMENTS)
        documents = self._find(
            "document_statuses",
            tenant_filter(self._tenant_id, {"user_id": exact_user_id}),
            sort=[("updated_at", -1), ("document_type", 1), ("document_id", 1)],
            limit=bounded_limit,
        )
        records: tuple[DocumentRecord, ...] = tuple(
            self._decode("document", document, document_from_document)
            for document in documents
        )
        for record in records:
            self._assert_owned_record(record.tenant_id, record.user_id, exact_user_id)
        return tuple(
            sorted(
                records,
                key=lambda item: (
                    -item.updated_at.timestamp(),
                    item.document_type,
                    item.document_id,
                ),
            )
        )

    def recent_conversations(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[ConversationRecord, ...]:
        exact_user_id = require_opaque_lookup_id(user_id, field_name="user_id")
        bounded_limit = _require_limit(limit, maximum=_MAX_CONVERSATIONS)
        documents = self._find(
            "conversations",
            tenant_filter(self._tenant_id, {"user_id": exact_user_id}),
            sort=[("updated_at", -1), ("conversation_id", 1)],
            limit=bounded_limit,
        )
        records: tuple[ConversationRecord, ...] = tuple(
            self._decode("conversation", document, conversation_from_document)
            for document in documents
        )
        for record in records:
            self._assert_owned_record(record.tenant_id, record.user_id, exact_user_id)
        return tuple(
            sorted(
                records,
                key=lambda item: (-item.updated_at.timestamp(), item.conversation_id),
            )
        )

    def messages(
        self,
        *,
        conversation_id: str,
        user_id: str,
        limit: int,
    ) -> tuple[BusinessMessageRecord, ...]:
        exact_conversation_id = require_opaque_lookup_id(
            conversation_id,
            field_name="conversation_id",
        )
        exact_user_id = require_opaque_lookup_id(user_id, field_name="user_id")
        bounded_limit = _require_limit(limit, maximum=_MAX_MESSAGES)
        documents = self._find(
            "messages",
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": exact_conversation_id,
                    "user_id": exact_user_id,
                },
            ),
            sort=[("sequence", -1), ("message_id", 1)],
            limit=bounded_limit,
        )
        records: tuple[BusinessMessageRecord, ...] = tuple(
            self._decode("message", document, message_from_document)
            for document in documents
        )
        for record in records:
            self._assert_owned_record(record.tenant_id, record.user_id, exact_user_id)
            if record.conversation_id != exact_conversation_id:
                raise RepositoryContractError(
                    "stored message contradicts the conversation query"
                )
        return tuple(sorted(records, key=lambda item: (item.sequence, item.message_id)))

    def _find(
        self,
        collection: str,
        query: dict[str, object],
        *,
        sort: list[tuple[str, int]],
        limit: int,
    ) -> list[dict[str, object]]:
        values = list(
            self._database[collection].find(
                query,
                sort=sort,
                limit=limit,
                max_time_ms=self._max_time_ms,
            )
        )
        if any(not isinstance(value, dict) for value in values):
            raise RepositoryContractError("Mongo business read returned a non-document")
        return cast(list[dict[str, object]], values)

    def _assert_record_tenant(self, record_tenant_id: str) -> None:
        assert_tenant_scope(self._tenant_id, record_tenant_id)

    def _assert_owned_record(
        self,
        record_tenant_id: str,
        record_user_id: str,
        expected_user_id: str,
    ) -> None:
        self._assert_record_tenant(record_tenant_id)
        if record_user_id != expected_user_id:
            raise RepositoryContractError("stored business record belongs to another user")

    @staticmethod
    def _decode[RecordT](
        label: str,
        document: dict[str, object],
        decoder: Callable[[Mapping[str, object]], RecordT],
    ) -> RecordT:
        try:
            return decoder(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError(f"stored {label} document is invalid") from exc


def _require_country(value: object) -> str:
    if type(value) is not str or _COUNTRY_CODE.fullmatch(value) is None:
        raise InvalidLookupKey("country")
    return value


def _require_language(value: object) -> str:
    if type(value) is not str or _LANGUAGE_CODE.fullmatch(value) is None:
        raise InvalidLookupKey("language")
    return value


def _require_observed_at(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise InvalidLookupKey("observed_at")
    return value.astimezone(UTC)


def _require_limit(value: object, *, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise InvalidLookupKey("limit")
    return value
