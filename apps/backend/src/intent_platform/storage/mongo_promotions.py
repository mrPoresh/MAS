from __future__ import annotations

from itertools import islice
from typing import Any, Protocol

from pydantic import ValidationError

from intent_platform.storage.business_codec import (
    business_document_payload,
    promotion_from_document,
)
from intent_platform.storage.business_models import PromotionRecord, PromotionRecordPage
from intent_platform.storage.errors import (
    DuplicatePromotionId,
    InvalidLookupKey,
    PromotionNotFound,
    RepositoryContractError,
)
from intent_platform.storage.tenant import (
    assert_tenant_scope,
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_COLLECTION = "promotions"


class _Collection(Protocol):
    def insert_one(self, document: dict[str, object]) -> object: ...

    def find(self, query: dict[str, object], **kwargs: object) -> Any: ...

    def find_one_and_update(
        self,
        query: dict[str, object],
        update: dict[str, object],
        **kwargs: object,
    ) -> dict[str, Any] | None: ...


class MongoPromotionCatalogRepository:
    """Tenant-scoped promotion catalog writes for the local admin boundary.

    The catalog is read by the run path, so every write keeps the exact shape the
    reader validates: eligibility is a bounded country list, presentations are one
    per language, and the enable switch never rewrites content.
    """

    def __init__(self, collection: _Collection, *, tenant_id: str) -> None:
        self._collection = collection
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def create(self, promotion: PromotionRecord) -> PromotionRecord:
        if not isinstance(promotion, PromotionRecord):
            raise RepositoryContractError("create requires a strict PromotionRecord")
        assert_tenant_scope(self._tenant_id, promotion.tenant_id)
        document = business_document_payload(promotion)
        document["_id"] = {
            "tenant_id": self._tenant_id,
            "promotion_id": promotion.promotion_id,
        }
        try:
            self._collection.insert_one(document)
        except Exception as exc:
            if _is_duplicate_key_error(exc):
                raise DuplicatePromotionId(
                    self._tenant_id,
                    promotion.promotion_id,
                ) from exc
            raise
        return promotion

    def set_enabled(self, *, promotion_id: str, enabled: bool) -> PromotionRecord:
        """Flip only the enable switch, and advance the revision that proves it."""

        safe_promotion_id = require_opaque_lookup_id(
            promotion_id,
            field_name="promotion_id",
        )
        if type(enabled) is not bool:
            raise InvalidLookupKey("enabled")
        document = self._collection.find_one_and_update(
            tenant_filter(self._tenant_id, {"promotion_id": safe_promotion_id}),
            {"$set": {"enabled": enabled}, "$inc": {"revision": 1}},
            return_document=True,
        )
        if document is None:
            raise PromotionNotFound(self._tenant_id, safe_promotion_id)
        record = self._record(document)
        if record.enabled != enabled:
            raise RepositoryContractError("promotion enable switch did not apply")
        return record

    def list_page(
        self,
        *,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage:
        """List the catalog using a bounded, stable keyset over promotion_id."""

        if type(limit) is not int or not 1 <= limit <= 100:
            raise InvalidLookupKey("limit")
        query = tenant_filter(self._tenant_id)
        if after_promotion_id is not None:
            safe_cursor = require_opaque_lookup_id(
                after_promotion_id,
                field_name="after_promotion_id",
            )
            # The caller supplies only a validated scalar. The adapter owns the
            # Mongo operator and retains the mandatory tenant fence.
            query["promotion_id"] = {"$gt": safe_cursor}

        cursor = self._collection.find(
            query,
            sort=[("promotion_id", 1)],
            limit=limit + 1,
        )
        documents = list(islice(cursor, limit + 1))
        try:
            records = tuple(self._record(document) for document in documents)
            has_more = len(records) > limit
            items = records[:limit]
            return PromotionRecordPage(
                tenant_id=self._tenant_id,
                items=items,
                next_after_promotion_id=items[-1].promotion_id if has_more else None,
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored promotion page is invalid") from exc

    def _record(self, document: dict[str, Any]) -> PromotionRecord:
        try:
            record = promotion_from_document(document)
        except (TypeError, ValueError, ValidationError) as exc:
            raise RepositoryContractError("stored promotion is invalid") from exc
        assert_tenant_scope(self._tenant_id, record.tenant_id)
        return record


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000
