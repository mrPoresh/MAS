from __future__ import annotations

import unittest
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.admin_promotions import (
    AdminPromotionConflict,
    AdminPromotionMissing,
    AdminPromotionsRejected,
    AdminPromotionsServiceError,
    AdminPromotionsUnavailable,
    NewPromotion,
)
from intent_platform.storage.business_models import (
    PromotionPresentation,
    PromotionRecord,
    PromotionRecordPage,
)

NOW = datetime(2026, 8, 17, 18, 30, tzinfo=UTC)
LATER = datetime(2026, 9, 17, 18, 30, tzinfo=UTC)
TOKEN = "admin-promotions-test-token-at-least-32-characters"


class _AdminPromotionsService:
    def __init__(self) -> None:
        self.create_calls: list[tuple[str, NewPromotion]] = []
        self.list_calls: list[tuple[str, str | None, int]] = []
        self.enabled_calls: list[tuple[str, str, bool]] = []
        self.error: Exception | None = None

    def create_promotion(
        self,
        *,
        tenant_id: str,
        draft: NewPromotion,
    ) -> PromotionRecord:
        self.create_calls.append((tenant_id, draft))
        if self.error is not None:
            raise self.error
        return _record(tenant_id=tenant_id)

    def set_promotion_enabled(
        self,
        *,
        tenant_id: str,
        promotion_id: str,
        enabled: bool,
    ) -> PromotionRecord:
        self.enabled_calls.append((tenant_id, promotion_id, enabled))
        if self.error is not None:
            raise self.error
        return _record(tenant_id=tenant_id, enabled=enabled, revision=2)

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


class AdminPromotionsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _AdminPromotionsService()
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
            }
        )
        app = create_app(
            settings=settings,
            admin_promotions_service=self.service,
            clock=lambda: NOW,
        )
        self.client = TestClient(
            app,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        )

    def tearDown(self) -> None:
        self.client.close()

    def test_create_uses_the_authenticated_tenant(self) -> None:
        response = self.client.post(
            "/v1/admin/promotions",
            json=_payload(tenant_id="tenant-b"),
        )

        # tenant_id is not an accepted field, so a forged one fails closed.
        self.assertEqual(422, response.status_code)
        self.assertEqual(0, len(self.service.create_calls))

    def test_create_returns_the_stored_promotion(self) -> None:
        response = self.client.post("/v1/admin/promotions", json=_payload())

        self.assertEqual(201, response.status_code, response.text)
        body = response.json()
        self.assertEqual("tenant-a", body["tenant_id"])
        self.assertEqual("promo-welcome", body["promotion_id"])
        self.assertEqual(["PL", "DE"], body["eligible_countries"])
        self.assertEqual("ru", body["presentations"][0]["language"])
        self.assertEqual(1, body["revision"])
        tenant_id, draft = self.service.create_calls[0]
        self.assertEqual("tenant-a", tenant_id)
        self.assertEqual("promo-welcome", draft.promotion_id)

    def test_list_passes_bounded_pagination(self) -> None:
        response = self.client.get(
            "/v1/admin/promotions",
            params={"limit": 10, "after_promotion_id": "promo-a"},
        )

        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("promo-welcome", response.json()["next_after_promotion_id"])
        self.assertEqual([("tenant-a", "promo-a", 10)], self.service.list_calls)

    def test_list_rejects_an_out_of_range_limit(self) -> None:
        for limit in (0, 101):
            with self.subTest(limit=limit):
                response = self.client.get(
                    "/v1/admin/promotions",
                    params={"limit": limit},
                )

                self.assertEqual(422, response.status_code)
        self.assertEqual([], self.service.list_calls)

    def test_enable_switch_only_carries_a_boolean(self) -> None:
        response = self.client.post(
            "/v1/admin/promotions/promo-welcome/enabled",
            json={"enabled": False},
        )

        self.assertEqual(200, response.status_code, response.text)
        self.assertFalse(response.json()["enabled"])
        self.assertEqual(2, response.json()["revision"])
        self.assertEqual([("tenant-a", "promo-welcome", False)], self.service.enabled_calls)

    def test_enable_switch_rejects_unknown_fields(self) -> None:
        response = self.client.post(
            "/v1/admin/promotions/promo-welcome/enabled",
            json={"enabled": True, "eligible_countries": ["RU"]},
        )

        self.assertEqual(422, response.status_code)
        self.assertEqual([], self.service.enabled_calls)

    def test_duplicate_presentation_language_is_rejected(self) -> None:
        response = self.client.post(
            "/v1/admin/promotions",
            json=_payload(
                presentations=[
                    {"language": "ru", "name": "A", "description": "A"},
                    {"language": "ru", "name": "B", "description": "B"},
                ]
            ),
        )

        self.assertEqual(422, response.status_code)
        self.assertEqual(0, len(self.service.create_calls))

    def test_duplicate_country_is_rejected(self) -> None:
        response = self.client.post(
            "/v1/admin/promotions",
            json=_payload(eligible_countries=["PL", "PL"]),
        )

        self.assertEqual(422, response.status_code)

    def test_a_lowercase_country_is_normalized_like_the_users_endpoint(self) -> None:
        response = self.client.post(
            "/v1/admin/promotions",
            json=_payload(eligible_countries=["pl", "de"]),
        )

        self.assertEqual(201, response.status_code, response.text)
        _, draft = self.service.create_calls[0]
        self.assertEqual(("PL", "DE"), draft.eligible_countries)

    def test_a_naive_timestamp_is_rejected(self) -> None:
        response = self.client.post(
            "/v1/admin/promotions",
            json=_payload(active_from="2026-08-17T18:30:00"),
        )

        self.assertEqual(422, response.status_code)
        self.assertEqual(0, len(self.service.create_calls))

    def test_service_errors_map_to_safe_status_codes(self) -> None:
        leak = "internal-detail-marker"
        cases = {
            AdminPromotionConflict(leak): (409, "promotion_id_conflict"),
            AdminPromotionMissing(leak): (404, "promotion_not_found"),
            AdminPromotionsRejected(leak): (400, "admin_promotions_rejected"),
            AdminPromotionsUnavailable(leak): (503, "admin_promotions_unavailable"),
            AdminPromotionsServiceError(leak): (500, "admin_promotions_failed"),
        }
        for error, (expected_status, expected_code) in cases.items():
            with self.subTest(error=type(error).__name__):
                self.service.error = error

                response = self.client.post("/v1/admin/promotions", json=_payload())

                self.assertEqual(expected_status, response.status_code)
                self.assertEqual(expected_code, response.json()["code"])
                self.assertNotIn(leak, response.text)

    def test_an_uncomposed_service_is_unavailable_not_a_crash(self) -> None:
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
            }
        )
        with TestClient(
            create_app(settings=settings, clock=lambda: NOW),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            response = client.get("/v1/admin/promotions")

        self.assertEqual(503, response.status_code)
        self.assertEqual("admin_promotions_unavailable", response.json()["code"])

    def test_promotions_require_the_admin_bearer(self) -> None:
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
            }
        )
        with TestClient(
            create_app(
                settings=settings,
                admin_promotions_service=self.service,
                clock=lambda: NOW,
            ),
            headers={"X-MAS-Tenant-ID": "tenant-a"},
        ) as client:
            response = client.get("/v1/admin/promotions")

        self.assertEqual(401, response.status_code)
        self.assertEqual([], self.service.list_calls)


if __name__ == "__main__":
    unittest.main()
