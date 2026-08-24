from __future__ import annotations

import unittest
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.admin_config_mutations import (
    build_admin_config_execution,
    state_payload_fingerprint,
)
from intent_platform.application.admin_promotions import (
    AdminPromotionConflict,
    AdminPromotionMissing,
    AdminPromotionsForbidden,
    AdminPromotionsRejected,
    AdminPromotionsServiceError,
    AdminPromotionsUnavailable,
    NewPromotion,
    PromotionMutationOutcome,
)
from intent_platform.domain.admin_config_mutations import (
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigPrincipal,
    AdminConfigReceipt,
    AdminConfigResourceKind,
    AdminConfigRole,
    AdminConfigTargetRef,
    expected_admin_config_receipt_id,
)
from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.business_models import (
    PromotionPresentation,
    PromotionRecord,
    PromotionRecordPage,
)

NOW = datetime(2026, 8, 17, 18, 30, tzinfo=UTC)
LATER = datetime(2026, 9, 17, 18, 30, tzinfo=UTC)
TOKEN = "admin-promotions-tester-token-at-least-32-characters"
OWNER_TOKEN = "admin-promotions-owner-token-at-least-32-characters"
IDEMPOTENCY_KEY = "admin-promotion-mutation-1"


class _AdminPromotionsService:
    def __init__(self) -> None:
        self.create_calls: list[tuple[AdminConfigPrincipal, NewPromotion, str, datetime]] = []
        self.list_calls: list[tuple[str, str | None, int]] = []
        self.enabled_calls: list[tuple[AdminConfigPrincipal, str, bool, int, str, datetime]] = []
        self.error: Exception | None = None
        self.receipt_status = ReceiptStatus.COMPLETED

    def create_promotion(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewPromotion,
        idempotency_key: str,
        now: datetime,
    ) -> PromotionMutationOutcome:
        if self.error is not None:
            raise self.error
        if principal.role != AdminConfigRole.OWNER:
            raise AdminPromotionsForbidden("owner role is required")
        self.create_calls.append((principal, draft, idempotency_key, now))
        execution = build_admin_config_execution(
            principal=principal,
            operation=AdminConfigOperation.CREATE,
            target=AdminConfigTargetRef(
                tenant_id=principal.tenant_id,
                resource_kind=AdminConfigResourceKind.PROMOTION,
                resource_id=draft.promotion_id,
            ),
            expected_revision=0,
            desired_state=None,
            payload_fingerprint=fingerprint_text(draft.canonical_fingerprint()),
            idempotency_key=idempotency_key,
            now=now,
        )
        return self._outcome(
            execution,
            record=_record(tenant_id=principal.tenant_id),
            before_revision=0,
            now=now,
        )

    def set_promotion_enabled(
        self,
        *,
        principal: AdminConfigPrincipal,
        promotion_id: str,
        enabled: bool,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> PromotionMutationOutcome:
        if self.error is not None:
            raise self.error
        if principal.role != AdminConfigRole.OWNER:
            raise AdminPromotionsForbidden("owner role is required")
        self.enabled_calls.append(
            (
                principal,
                promotion_id,
                enabled,
                expected_revision,
                idempotency_key,
                now,
            )
        )
        execution = build_admin_config_execution(
            principal=principal,
            operation=AdminConfigOperation.SET_ENABLED,
            target=AdminConfigTargetRef(
                tenant_id=principal.tenant_id,
                resource_kind=AdminConfigResourceKind.PROMOTION,
                resource_id=promotion_id,
            ),
            expected_revision=expected_revision,
            desired_state=enabled,
            payload_fingerprint=state_payload_fingerprint(
                operation=AdminConfigOperation.SET_ENABLED,
                state=enabled,
            ),
            idempotency_key=idempotency_key,
            now=now,
        )
        return self._outcome(
            execution,
            record=_record(
                tenant_id=principal.tenant_id,
                enabled=enabled,
                revision=expected_revision + 1,
            ),
            before_revision=expected_revision,
            now=now,
        )

    def list_promotions(
        self,
        *,
        tenant_id: str,
        after_promotion_id: str | None,
        limit: int,
    ) -> PromotionRecordPage:
        self.list_calls.append((tenant_id, after_promotion_id, limit))
        if self.error is not None:
            raise self.error
        return PromotionRecordPage(
            tenant_id=tenant_id,
            items=(_record(tenant_id=tenant_id),),
            next_after_promotion_id="promo-welcome",
        )

    def _outcome(
        self,
        execution: AdminConfigExecution,
        *,
        record: PromotionRecord,
        before_revision: int,
        now: datetime,
    ) -> PromotionMutationOutcome:
        completed = self.receipt_status == ReceiptStatus.COMPLETED
        command_ref = execution.command.to_ref()
        return PromotionMutationOutcome(
            receipt=AdminConfigReceipt(
                receipt_id=expected_admin_config_receipt_id(
                    tenant_id=execution.command.tenant_id,
                    command_ref=command_ref,
                ),
                tenant_id=execution.command.tenant_id,
                command_ref=command_ref,
                operation=execution.command.operation,
                target=execution.command.target,
                idempotency_key=execution.command.idempotency_key,
                status=self.receipt_status,
                before_revision=before_revision,
                after_revision=(before_revision + 1 if completed else before_revision),
                result_fingerprint=(record.canonical_fingerprint() if completed else None),
                result_code=(
                    "admin_promotion_mutation_completed"
                    if completed
                    else "admin_promotion_revision_stale"
                ),
                completed_at=now,
            ),
            promotion=record,
        )


def _record(
    *,
    tenant_id: str,
    enabled: bool = True,
    revision: int = 1,
) -> PromotionRecord:
    return PromotionRecord(
        tenant_id=tenant_id,
        promotion_id="promo-welcome",
        eligible_countries=("PL", "DE"),
        presentations=(
            PromotionPresentation(
                language="ru",
                name="Приветственный бонус",
                description="Бонус для новых игроков.",
            ),
        ),
        enabled=enabled,
        active_from=NOW,
        active_until=LATER,
        revision=revision,
    )


def _payload(**updates: object) -> dict[str, object]:
    values: dict[str, object] = {
        "promotion_id": "promo-welcome",
        "eligible_countries": ["PL", "DE"],
        "presentations": [
            {
                "language": "ru",
                "name": "Приветственный бонус",
                "description": "Бонус для новых игроков.",
            }
        ],
        "enabled": True,
        "active_from": NOW.isoformat(),
        "active_until": LATER.isoformat(),
    }
    values.update(updates)
    return values


def _settings() -> AppSettings:
    return AppSettings.model_validate(
        {
            "env": RuntimeEnvironment.TEST,
            "tenants": ("tenant-a", "tenant-b"),
            "local_ingress_token": TOKEN,
            "local_admin_owner_token": OWNER_TOKEN,
        }
    )


class AdminPromotionsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _AdminPromotionsService()
        self.app = create_app(
            settings=_settings(),
            admin_promotions_service=self.service,
            clock=lambda: NOW,
        )
        self.client = TestClient(
            self.app,
            headers={
                "Authorization": f"Bearer {OWNER_TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
                "Idempotency-Key": IDEMPOTENCY_KEY,
            },
        )

    def tearDown(self) -> None:
        self.client.close()

    def test_create_returns_exact_receipt_and_owner_scoped_promotion(self) -> None:
        response = self.client.post("/v1/admin/promotions", json=_payload())

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("completed", body["receipt"]["status"])
        self.assertEqual(IDEMPOTENCY_KEY, body["receipt"]["idempotency_key"])
        self.assertEqual("tenant-a", body["promotion"]["tenant_id"])
        self.assertEqual("promo-welcome", body["promotion"]["promotion_id"])
        principal, draft, key, now = self.service.create_calls[0]
        self.assertEqual(AdminConfigRole.OWNER, principal.role)
        self.assertEqual("tenant-a", principal.tenant_id)
        self.assertEqual("promo-welcome", draft.promotion_id)
        self.assertEqual(IDEMPOTENCY_KEY, key)
        self.assertEqual(NOW, now)

    def test_toggle_passes_expected_revision_and_idempotency(self) -> None:
        response = self.client.post(
            "/v1/admin/promotions/promo-welcome/enabled",
            json={"enabled": False, "expected_revision": 7},
        )

        self.assertEqual(200, response.status_code, response.text)
        self.assertFalse(response.json()["promotion"]["enabled"])
        self.assertEqual(8, response.json()["promotion"]["revision"])
        principal, promotion_id, enabled, revision, key, now = self.service.enabled_calls[0]
        self.assertEqual(AdminConfigRole.OWNER, principal.role)
        self.assertEqual("promo-welcome", promotion_id)
        self.assertFalse(enabled)
        self.assertEqual(7, revision)
        self.assertEqual(IDEMPOTENCY_KEY, key)
        self.assertEqual(NOW, now)

    def test_missing_idempotency_or_expected_revision_is_rejected(self) -> None:
        with TestClient(
            self.app,
            headers={
                "Authorization": f"Bearer {OWNER_TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            missing_key = client.post("/v1/admin/promotions", json=_payload())
        missing_revision = self.client.post(
            "/v1/admin/promotions/promo-welcome/enabled",
            json={"enabled": False},
        )

        self.assertEqual(422, missing_key.status_code)
        self.assertEqual(422, missing_revision.status_code)
        self.assertEqual([], self.service.create_calls)
        self.assertEqual([], self.service.enabled_calls)

    def test_tester_and_client_owned_authority_fail_closed(self) -> None:
        tester = self.client.post(
            "/v1/admin/promotions",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json=_payload(),
        )
        forged_header = self.client.post(
            "/v1/admin/promotions",
            headers={"X-MAS-Admin-Role": "owner"},
            json=_payload(),
        )
        forged_body = self.client.post(
            "/v1/admin/promotions",
            json=_payload(tenant_id="tenant-b", role="owner"),
        )

        self.assertEqual(403, tester.status_code)
        self.assertEqual(400, forged_header.status_code)
        self.assertEqual(422, forged_body.status_code)
        self.assertEqual([], self.service.create_calls)

    def test_non_completed_receipt_is_visible_and_not_a_successful_resource(self) -> None:
        self.service.receipt_status = ReceiptStatus.REJECTED_STALE
        response = self.client.post(
            "/v1/admin/promotions/promo-welcome/enabled",
            json={"enabled": False, "expected_revision": 7},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual("rejected_stale", response.json()["receipt"]["status"])
        self.assertEqual(7, response.json()["receipt"]["before_revision"])

    def test_list_passes_bounded_tenant_pagination(self) -> None:
        response = self.client.get(
            "/v1/admin/promotions",
            params={"limit": 10, "after_promotion_id": "promo-a"},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual([("tenant-a", "promo-a", 10)], self.service.list_calls)
        self.assertEqual("promo-welcome", response.json()["next_after_promotion_id"])

        self.assertEqual(
            422,
            self.client.get("/v1/admin/promotions", params={"limit": 101}).status_code,
        )

    def test_strict_create_contract_rejects_duplicate_and_naive_values(self) -> None:
        duplicate_language = self.client.post(
            "/v1/admin/promotions",
            json=_payload(
                presentations=[
                    {"language": "ru", "name": "A", "description": "A"},
                    {"language": "ru", "name": "B", "description": "B"},
                ]
            ),
        )
        duplicate_country = self.client.post(
            "/v1/admin/promotions",
            json=_payload(eligible_countries=["PL", "PL"]),
        )
        naive_time = self.client.post(
            "/v1/admin/promotions",
            json=_payload(active_from="2026-08-17T18:30:00"),
        )

        self.assertEqual(422, duplicate_language.status_code)
        self.assertEqual(422, duplicate_country.status_code)
        self.assertEqual(422, naive_time.status_code)
        self.assertEqual([], self.service.create_calls)

    def test_service_errors_map_to_safe_status_codes(self) -> None:
        leak = "internal-detail-marker"
        cases = {
            AdminPromotionConflict(leak): (409, "admin_config_mutation_conflict"),
            AdminPromotionMissing(leak): (404, "promotion_not_found"),
            AdminPromotionsRejected(leak): (400, "admin_promotions_rejected"),
            AdminPromotionsForbidden(leak): (403, "admin_config_owner_required"),
            AdminPromotionsUnavailable(leak): (503, "admin_promotions_unavailable"),
            AdminPromotionsServiceError(leak): (500, "admin_promotions_failed"),
        }
        for error, (expected_status, expected_code) in cases.items():
            with self.subTest(error=type(error).__name__):
                self.service.error = error
                response = self.client.post(
                    "/v1/admin/promotions",
                    json=_payload(),
                )
                self.assertEqual(expected_status, response.status_code)
                self.assertEqual(expected_code, response.json()["code"])
                self.assertNotIn(leak, response.text)

    def test_uncomposed_service_and_missing_bearer_fail_safely(self) -> None:
        with TestClient(
            create_app(settings=_settings(), clock=lambda: NOW),
            headers={
                "Authorization": f"Bearer {OWNER_TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            unavailable = client.get("/v1/admin/promotions")
        with TestClient(
            create_app(
                settings=_settings(),
                admin_promotions_service=self.service,
                clock=lambda: NOW,
            ),
            headers={"X-MAS-Tenant-ID": "tenant-a"},
        ) as client:
            unauthenticated = client.get("/v1/admin/promotions")

        self.assertEqual(503, unavailable.status_code)
        self.assertEqual("admin_promotions_unavailable", unavailable.json()["code"])
        self.assertEqual(401, unauthenticated.status_code)


if __name__ == "__main__":
    unittest.main()
