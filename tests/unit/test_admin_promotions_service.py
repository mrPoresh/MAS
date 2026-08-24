from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.application.admin_promotions import (
    AdminPromotionConflict,
    AdminPromotionsApplicationService,
    AdminPromotionsForbidden,
    AdminPromotionsRejected,
    AdminPromotionsUnavailable,
    NewPromotion,
    PromotionMutationOutcome,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigPrincipal,
    AdminConfigReceipt,
    AdminConfigRole,
    expected_admin_config_receipt_id,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.business_codec import business_document_payload
from intent_platform.storage.business_models import (
    PromotionPresentation,
    PromotionRecord,
    PromotionRecordPage,
)
from intent_platform.storage.errors import (
    AdminConfigIdempotencyConflict,
    IdentityRepositoryError,
    InvalidLookupKey,
    RepositoryContractError,
)
from intent_platform.storage.mongo_promotions import MongoPromotionCatalogRepository
from pydantic import ValidationError

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=30)
TENANT = "tenant-a"
AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="local-admin-bearer",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:local-admin-bearer:1.0.0"),
)


def _principal(
    *,
    tenant_id: str = TENANT,
    role: AdminConfigRole = AdminConfigRole.OWNER,
) -> AdminConfigPrincipal:
    return AdminConfigPrincipal(
        tenant_id=tenant_id,
        actor_id="admin-owner",
        role=role,
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=NOW,
    )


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
        if any((item.get("tenant_id"), item.get("promotion_id")) == key for item in self.documents):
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


class _MutationRepository:
    def __init__(self, tenant_id: str = TENANT) -> None:
        self.tenant_id = tenant_id
        self.executions: list[AdminConfigExecution] = []
        self.create_records: list[PromotionRecord | None] = []
        self.error: Exception | None = None
        self.outcome_override: PromotionMutationOutcome | None = None
        self.page = PromotionRecordPage(tenant_id=tenant_id, items=())

    def execute_mutation(
        self,
        execution: AdminConfigExecution,
        *,
        create_record: PromotionRecord | None,
        completed_at: datetime,
    ) -> PromotionMutationOutcome:
        if self.error is not None:
            raise self.error
        self.executions.append(execution)
        self.create_records.append(create_record)
        if self.outcome_override is not None:
            return self.outcome_override
        if create_record is not None:
            result = create_record
            before_revision = 0
        else:
            result = _record(
                promotion_id=execution.command.target.resource_id,
                enabled=bool(execution.command.desired_state),
                revision=execution.command.expected_revision + 1,
            )
            before_revision = execution.command.expected_revision
        command_ref = execution.command.to_ref()
        return PromotionMutationOutcome(
            receipt=AdminConfigReceipt(
                receipt_id=expected_admin_config_receipt_id(
                    tenant_id=self.tenant_id,
                    command_ref=command_ref,
                ),
                tenant_id=self.tenant_id,
                command_ref=command_ref,
                operation=execution.command.operation,
                target=execution.command.target,
                idempotency_key=execution.command.idempotency_key,
                status=ReceiptStatus.COMPLETED,
                before_revision=before_revision,
                after_revision=before_revision + 1,
                result_fingerprint=result.canonical_fingerprint(),
                result_code="admin_promotion_mutation_completed",
                completed_at=completed_at,
            ),
            promotion=result,
        )

    def list_page(
        self,
        *,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage:
        del after_promotion_id
        if not 1 <= limit <= 100:
            raise InvalidLookupKey("limit")
        return self.page


class PromotionCatalogRepositoryTests(unittest.TestCase):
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

    def test_provider_failure_is_translated_at_the_adapter_boundary(self) -> None:
        class _BrokenCollection(_Collection):
            def find(
                self,
                query: dict[str, object],
                *,
                sort: list[tuple[str, int]] | None = None,
                limit: int | None = None,
            ) -> list[dict[str, object]]:
                del query, sort, limit
                raise ConnectionError("mongo is down")

        repository = MongoPromotionCatalogRepository(_BrokenCollection(), tenant_id=TENANT)  # type: ignore[arg-type]

        with self.assertRaises(IdentityRepositoryError) as raised:
            repository.list_page(after_promotion_id=None, limit=10)

        self.assertIsInstance(raised.exception.__cause__, ConnectionError)


class AdminPromotionsServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository = _MutationRepository()
        self.service = AdminPromotionsApplicationService(
            repository_factory=lambda tenant_id: self.repository
        )

    def test_create_uses_owner_principal_revision_zero_and_receipt(self) -> None:
        outcome = self.service.create_promotion(
            principal=_principal(),
            draft=_draft(),
            idempotency_key="create-promo-1",
            now=NOW,
        )

        self.assertEqual(ReceiptStatus.COMPLETED, outcome.receipt.status)
        assert outcome.promotion is not None
        self.assertEqual(TENANT, outcome.promotion.tenant_id)
        self.assertEqual(1, outcome.promotion.revision)
        execution = self.repository.executions[0]
        self.assertEqual(0, execution.command.expected_revision)
        self.assertEqual(execution.command.to_ref(), outcome.receipt.command_ref)

    def test_set_enabled_requires_expected_revision_and_preserves_cas(self) -> None:
        outcome = self.service.set_promotion_enabled(
            principal=_principal(),
            promotion_id="promo-welcome",
            enabled=False,
            expected_revision=4,
            idempotency_key="disable-promo-1",
            now=NOW,
        )

        self.assertEqual(ReceiptStatus.COMPLETED, outcome.receipt.status)
        self.assertEqual(4, outcome.receipt.before_revision)
        self.assertEqual(5, outcome.receipt.after_revision)
        assert outcome.promotion is not None
        self.assertFalse(outcome.promotion.enabled)

    def test_tester_is_denied_before_repository_execution(self) -> None:
        with self.assertRaises(AdminPromotionsForbidden):
            self.service.create_promotion(
                principal=_principal(role=AdminConfigRole.TESTER),
                draft=_draft(),
                idempotency_key="forbidden-promo",
                now=NOW,
            )
        self.assertEqual([], self.repository.executions)

    def test_idempotency_conflict_is_typed(self) -> None:
        self.repository.error = AdminConfigIdempotencyConflict("reused")
        with self.assertRaises(AdminPromotionConflict):
            self.service.create_promotion(
                principal=_principal(),
                draft=_draft(),
                idempotency_key="reused-key",
                now=NOW,
            )

    def test_an_invalid_active_window_is_a_caller_mistake(self) -> None:
        # active_until before active_from is rejected by the domain record, and
        # every field of the draft is client-supplied, so this is a 400, not a 500.
        with self.assertRaises(AdminPromotionsRejected):
            self.service.create_promotion(
                principal=_principal(),
                draft=_draft(active_until=NOW - timedelta(days=1)),
                idempotency_key="bad-window",
                now=NOW,
            )

    def test_a_non_draft_is_refused(self) -> None:
        with self.assertRaises(AdminPromotionsRejected):
            self.service.create_promotion(
                principal=_principal(),
                draft={"promotion_id": "promo-welcome"},  # type: ignore[arg-type]
                idempotency_key="not-a-draft",
                now=NOW,
            )

    def test_a_repository_from_another_tenant_is_refused(self) -> None:
        service = AdminPromotionsApplicationService(
            repository_factory=lambda tenant_id: _MutationRepository("tenant-b")
        )

        with self.assertRaises(AdminPromotionsUnavailable):
            service.list_promotions(tenant_id=TENANT, after_promotion_id=None, limit=10)

    def test_a_bad_page_boundary_is_rejected(self) -> None:
        with self.assertRaises(AdminPromotionsRejected):
            self.service.list_promotions(
                tenant_id=TENANT,
                after_promotion_id=None,
                limit=0,
            )

    def test_a_neutral_repository_failure_is_unavailable_not_a_crash(self) -> None:
        self.repository.error = IdentityRepositoryError("repository is unavailable")

        class _BrokenMutationRepository(_MutationRepository):
            def list_page(
                self,
                *,
                after_promotion_id: str | None,
                limit: int,
            ) -> PromotionRecordPage:
                del after_promotion_id, limit
                raise IdentityRepositoryError("repository is unavailable")

        service = AdminPromotionsApplicationService(
            repository_factory=lambda tenant_id: _BrokenMutationRepository()
        )
        with self.assertRaises(AdminPromotionsUnavailable):
            service.list_promotions(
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
