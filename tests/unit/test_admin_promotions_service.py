from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.application.admin_promotions import (
    AdminPromotionConflict,
    AdminPromotionMissing,
    AdminPromotionsApplicationService,
    AdminPromotionsRejected,
    AdminPromotionsUnavailable,
    NewPromotion,
)
from intent_platform.storage.business_codec import business_document_payload
from intent_platform.storage.business_models import (
    PromotionPresentation,
    PromotionRecord,
    PromotionRecordPage,
)
from intent_platform.storage.errors import (
    DuplicatePromotionId,
    InvalidLookupKey,
    PromotionNotFound,
    RepositoryContractError,
    TenantScopeMismatch,
)
from intent_platform.storage.mongo_promotions import MongoPromotionCatalogRepository
from pydantic import ValidationError

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=30)
TENANT = "tenant-a"


class _DuplicateKeyError(RuntimeError):
    code = 11000


def _presentation(language: str = "ru") -> PromotionPresentation:
    return PromotionPresentation(
        language=language,
        name="Приветственный бонус",
        description="Бонус для новых игроков.",
    )


def _draft(**updates: object) -> NewPromotion:
    values: dict[str, object] = {
        "promotion_id": "promo-welcome",
        "eligible_countries": ("PL", "DE"),
        "presentations": (_presentation(),),
        "enabled": True,
        "active_from": NOW,
        "active_until": LATER,
    }
    values.update(updates)
    return NewPromotion.model_validate(values)


def _record(
    *,
    promotion_id: str = "promo-welcome",
    tenant_id: str = TENANT,
    enabled: bool = True,
    revision: int = 1,
) -> PromotionRecord:
    return PromotionRecord(
        tenant_id=tenant_id,
        promotion_id=promotion_id,
        eligible_countries=("PL", "DE"),
        presentations=(_presentation(),),
        enabled=enabled,
        active_from=NOW,
        active_until=LATER,
        revision=revision,
    )


class _Collection:
    """Minimal fake covering exactly what the promotion repository uses."""

    def __init__(self, documents: list[dict[str, object]] | None = None) -> None:
        self.documents = documents if documents is not None else []
        self.fail_insert_duplicate = False

    def insert_one(self, document: dict[str, object]) -> object:
        if self.fail_insert_duplicate:
            raise _DuplicateKeyError("duplicate promotion")
        key = (document.get("tenant_id"), document.get("promotion_id"))
        if any(
            (item.get("tenant_id"), item.get("promotion_id")) == key
            for item in self.documents
        ):
            raise _DuplicateKeyError("duplicate promotion")
        self.documents.append(dict(document))
        return object()

    def find(
        self,
        query: dict[str, object],
        *,
        sort: list[tuple[str, int]] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, object]]:
        matches = [item for item in self.documents if _matches(item, query)]
        matches.sort(key=lambda item: str(item.get("promotion_id")))
        return matches if limit is None else matches[:limit]

    def find_one_and_update(
        self,
        query: dict[str, object],
        update: dict[str, object],
        *,
        return_document: bool = False,
    ) -> dict[str, object] | None:
        document = next(
            (item for item in self.documents if _matches(item, query)),
            None,
        )
        if document is None:
            return None
        for field, value in update.get("$set", {}).items():  # type: ignore[union-attr]
            document[field] = value
        for field, value in update.get("$inc", {}).items():  # type: ignore[union-attr]
            document[field] = int(document.get(field, 0)) + int(value)
        return dict(document)


def _matches(document: dict[str, object], query: dict[str, object]) -> bool:
    for field, expected in query.items():
        actual = document.get(field)
        if isinstance(expected, dict):
            for operator, boundary in expected.items():
                if operator == "$gt" and not (actual is not None and actual > boundary):
                    return False
        elif actual != expected:
            return False
    return True


def _seeded(*promotion_ids: str) -> _Collection:
    collection = _Collection()
    for promotion_id in promotion_ids:
        collection.insert_one(business_document_payload(_record(promotion_id=promotion_id)))
    return collection


def _service(collection: _Collection) -> AdminPromotionsApplicationService:
    return AdminPromotionsApplicationService(
        repository_factory=lambda tenant_id: MongoPromotionCatalogRepository(
            collection,  # type: ignore[arg-type]
            tenant_id=tenant_id,
        )
    )


class PromotionCatalogRepositoryTests(unittest.TestCase):
    def test_a_promotion_is_stored_in_the_shape_the_reader_validates(self) -> None:
        collection = _Collection()
        repository = MongoPromotionCatalogRepository(collection, tenant_id=TENANT)  # type: ignore[arg-type]

        repository.create(_record())

        stored = collection.documents[0]
        self.assertEqual(TENANT, stored["tenant_id"])
        self.assertEqual(["PL", "DE"], stored["eligible_countries"])
        self.assertEqual({"tenant_id": TENANT, "promotion_id": "promo-welcome"}, stored["_id"])

    def test_a_duplicate_promotion_id_is_reported_as_such(self) -> None:
        repository = MongoPromotionCatalogRepository(_seeded("promo-welcome"), tenant_id=TENANT)  # type: ignore[arg-type]

        with self.assertRaises(DuplicatePromotionId):
            repository.create(_record())

    def test_a_cross_tenant_promotion_cannot_be_written(self) -> None:
        repository = MongoPromotionCatalogRepository(_Collection(), tenant_id=TENANT)  # type: ignore[arg-type]

        with self.assertRaises(TenantScopeMismatch):
            repository.create(_record(tenant_id="tenant-b"))

    def test_the_enable_switch_advances_the_revision(self) -> None:
        collection = _seeded("promo-welcome")
        repository = MongoPromotionCatalogRepository(collection, tenant_id=TENANT)  # type: ignore[arg-type]

        record = repository.set_enabled(promotion_id="promo-welcome", enabled=False)

        self.assertFalse(record.enabled)
        self.assertEqual(2, record.revision)
        self.assertEqual(("PL", "DE"), record.eligible_countries)

    def test_the_enable_switch_fails_closed_on_an_unknown_promotion(self) -> None:
        repository = MongoPromotionCatalogRepository(_Collection(), tenant_id=TENANT)  # type: ignore[arg-type]

        with self.assertRaises(PromotionNotFound):
            repository.set_enabled(promotion_id="promo-missing", enabled=False)

    def test_the_enable_switch_requires_a_real_boolean(self) -> None:
        repository = MongoPromotionCatalogRepository(_seeded("promo-welcome"), tenant_id=TENANT)  # type: ignore[arg-type]

        with self.assertRaises(InvalidLookupKey):
            repository.set_enabled(promotion_id="promo-welcome", enabled=1)  # type: ignore[arg-type]

    def test_the_page_is_keyset_ordered_and_bounded(self) -> None:
        collection = _seeded("promo-c", "promo-a", "promo-b")
        repository = MongoPromotionCatalogRepository(collection, tenant_id=TENANT)  # type: ignore[arg-type]

        first = repository.list_page(after_promotion_id=None, limit=2)
        second = repository.list_page(after_promotion_id=first.next_after_promotion_id, limit=2)

        self.assertEqual(("promo-a", "promo-b"), tuple(i.promotion_id for i in first.items))
        self.assertEqual("promo-b", first.next_after_promotion_id)
        self.assertEqual(("promo-c",), tuple(i.promotion_id for i in second.items))
        self.assertIsNone(second.next_after_promotion_id)

    def test_an_out_of_range_limit_is_refused(self) -> None:
        repository = MongoPromotionCatalogRepository(_Collection(), tenant_id=TENANT)  # type: ignore[arg-type]

        for limit in (0, 101, True, "10"):
            with self.subTest(limit=limit), self.assertRaises(InvalidLookupKey):
                repository.list_page(after_promotion_id=None, limit=limit)  # type: ignore[arg-type]

    def test_another_tenant_sees_nothing(self) -> None:
        collection = _seeded("promo-welcome")
        repository = MongoPromotionCatalogRepository(collection, tenant_id="tenant-b")  # type: ignore[arg-type]

        page = repository.list_page(after_promotion_id=None, limit=10)

        self.assertEqual((), page.items)

    def test_malformed_storage_fails_closed(self) -> None:
        collection = _seeded("promo-welcome")
        collection.documents[0]["eligible_countries"] = "PL"

        repository = MongoPromotionCatalogRepository(collection, tenant_id=TENANT)  # type: ignore[arg-type]

        with self.assertRaises(RepositoryContractError):
            repository.list_page(after_promotion_id=None, limit=10)


class AdminPromotionsServiceTests(unittest.TestCase):
    def test_the_service_owns_tenant_scope_and_the_first_revision(self) -> None:
        collection = _Collection()

        record = _service(collection).create_promotion(tenant_id=TENANT, draft=_draft())

        self.assertEqual(TENANT, record.tenant_id)
        self.assertEqual(1, record.revision)
        self.assertEqual(1, len(collection.documents))

    def test_a_duplicate_id_becomes_a_conflict(self) -> None:
        with self.assertRaises(AdminPromotionConflict):
            _service(_seeded("promo-welcome")).create_promotion(
                tenant_id=TENANT,
                draft=_draft(),
            )

    def test_an_unknown_promotion_becomes_a_missing_error(self) -> None:
        with self.assertRaises(AdminPromotionMissing):
            _service(_Collection()).set_promotion_enabled(
                tenant_id=TENANT,
                promotion_id="promo-missing",
                enabled=False,
            )

    def test_an_invalid_active_window_is_a_caller_mistake(self) -> None:
        # active_until before active_from is rejected by the domain record, and
        # every field of the draft is client-supplied, so this is a 400, not a 500.
        with self.assertRaises(AdminPromotionsRejected):
            _service(_Collection()).create_promotion(
                tenant_id=TENANT,
                draft=_draft(active_until=NOW - timedelta(days=1)),
            )

    def test_a_non_draft_is_refused(self) -> None:
        with self.assertRaises(AdminPromotionsRejected):
            _service(_Collection()).create_promotion(
                tenant_id=TENANT,
                draft={"promotion_id": "promo-welcome"},  # type: ignore[arg-type]
            )

    def test_a_repository_from_another_tenant_is_refused(self) -> None:
        service = AdminPromotionsApplicationService(
            repository_factory=lambda tenant_id: MongoPromotionCatalogRepository(
                _Collection(),  # type: ignore[arg-type]
                tenant_id="tenant-b",
            )
        )

        with self.assertRaises(AdminPromotionsUnavailable):
            service.list_promotions(tenant_id=TENANT, after_promotion_id=None, limit=10)

    def test_a_bad_page_boundary_is_rejected(self) -> None:
        with self.assertRaises(AdminPromotionsRejected):
            _service(_Collection()).list_promotions(
                tenant_id=TENANT,
                after_promotion_id=None,
                limit=0,
            )

    def test_a_provider_failure_is_unavailable_not_a_crash(self) -> None:
        class _Broken(_Collection):
            def find(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
                raise ConnectionError("mongo is down")

        with self.assertRaises(AdminPromotionsUnavailable):
            _service(_Broken()).list_promotions(
                tenant_id=TENANT,
                after_promotion_id=None,
                limit=10,
            )

    def test_the_page_contract_rejects_an_unordered_page(self) -> None:
        with self.assertRaises(ValidationError):
            PromotionRecordPage(
                tenant_id=TENANT,
                items=(_record(promotion_id="promo-b"), _record(promotion_id="promo-a")),
            )

    def test_the_page_contract_rejects_a_cross_tenant_record(self) -> None:
        with self.assertRaises(ValidationError):
            PromotionRecordPage(
                tenant_id=TENANT,
                items=(_record(tenant_id="tenant-b"),),
            )


if __name__ == "__main__":
    unittest.main()
