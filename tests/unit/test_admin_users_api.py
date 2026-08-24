from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime
from decimal import Decimal

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.admin_users import (
    AdminUserEmailConflict,
    AdminUserIdConflict,
    AdminUsersServiceError,
    AdminUsersUnavailable,
    NewTestUser,
)
from intent_platform.storage.identity import UserRecord, UserRecordPage

NOW = datetime(2026, 8, 17, 18, 30, tzinfo=UTC)
SECRET = "mongodb://admin-user:admin-password@mongo.internal:27017/"
TOKEN = "admin-users-test-token-at-least-32-characters"


class _AdminUsersService:
    def __init__(self) -> None:
        self.create_calls: list[tuple[str, NewTestUser, datetime]] = []
        self.list_calls: list[tuple[str, str | None, int]] = []
        self.error: Exception | None = None

    def create_user(
        self,
        *,
        tenant_id: str,
        draft: NewTestUser,
        now: datetime,
    ) -> UserRecord:
        self.create_calls.append((tenant_id, draft, now))
        if self.error is not None:
            raise self.error
        return _record(tenant_id=tenant_id)

    def list_users(
        self,
        *,
        tenant_id: str,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        self.list_calls.append((tenant_id, after_user_id, limit))
        if self.error is not None:
            raise self.error
        return UserRecordPage(
            tenant_id=tenant_id,
            items=(_record(tenant_id=tenant_id, is_active=False),),
            next_after_user_id="user-generated-1",
        )


def _record(*, tenant_id: str, is_active: bool = True) -> UserRecord:
    return UserRecord(
        tenant_id=tenant_id,
        user_id="user-generated-1",
        email="customer@example.test",
        country="PL",
        roles=("vip",),
        turnover=Decimal("1250.50"),
        total_deposit=Decimal("300.00"),
        is_active=is_active,
        revision=1,
        created_at=NOW,
        updated_at=NOW,
    )


def _payload(**updates: object) -> dict[str, object]:
    values: dict[str, object] = {
        "email": "Customer@Example.test",
        "country": "pl",
        "roles": ["vip"],
        "turnover": "1250.50",
        "total_deposit": "300.00",
        "is_active": True,
    }
    values.update(updates)
    return values


class AdminUsersApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _AdminUsersService()
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
            }
        )
        app = create_app(
            settings=settings,
            admin_users_service=self.service,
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

    def test_admin_writes_stop_at_a_tenant_this_deployment_does_not_serve(self) -> None:
        """The admin surface is where the phantom brand was actually created."""

        response = self.client.post(
            "/v1/admin/users",
            headers={"X-MAS-Tenant-ID": "tenat-a"},
            json=_payload(),
        )

        self.assertEqual(403, response.status_code)
        self.assertEqual([], self.service.create_calls)

    def test_create_uses_auth_tenant_and_returns_decimal_strings(self) -> None:
        response = self.client.post(
            "/v1/admin/users",
            headers={"X-MAS-Trusted-Email": "attacker@example.test"},
            json=_payload(),
        )

        self.assertEqual(201, response.status_code)
        self.assertEqual("tenant-a", response.json()["tenant_id"])
        self.assertEqual("customer@example.test", response.json()["email"])
        self.assertEqual("1250.50", response.json()["turnover"])
        self.assertEqual("300.00", response.json()["total_deposit"])
        self.assertEqual(1, len(self.service.create_calls))
        tenant_id, draft, now = self.service.create_calls[0]
        self.assertEqual("tenant-a", tenant_id)
        self.assertEqual("customer@example.test", draft.email)
        self.assertEqual(NOW, now)

    def test_body_cannot_spoof_server_owned_identity_or_tenant_fields(self) -> None:
        response = self.client.post(
            "/v1/admin/users",
            json=_payload(
                tenant_id="tenant-attacker",
                user_id="user-attacker",
                email_normalized="attacker@example.test",
                revision=99,
                created_at="1999-01-01T00:00:00Z",
            ),
        )

        self.assertEqual(422, response.status_code)
        self.assertEqual("request_validation_failed", response.json()["code"])
        self.assertEqual([], self.service.create_calls)

    def test_amounts_are_exact_strings_and_roles_are_unique_and_bounded(self) -> None:
        numeric_amount = self.client.post(
            "/v1/admin/users",
            json=_payload(turnover=1250.5),
        )
        duplicate_roles = self.client.post(
            "/v1/admin/users",
            json=_payload(roles=["vip", "vip"]),
        )
        too_many_roles = self.client.post(
            "/v1/admin/users",
            json=_payload(roles=[f"role-{index}" for index in range(33)]),
        )

        self.assertEqual(422, numeric_amount.status_code)
        self.assertEqual(422, duplicate_roles.status_code)
        self.assertEqual(422, too_many_roles.status_code)
        self.assertEqual([], self.service.create_calls)

    def test_list_uses_strict_bounded_keyset_and_includes_inactive_user(self) -> None:
        response = self.client.get(
            "/v1/admin/users",
            params={"limit": "25", "after_user_id": "user-20"},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual([("tenant-a", "user-20", 25)], self.service.list_calls)
        self.assertFalse(response.json()["items"][0]["is_active"])
        self.assertEqual("user-generated-1", response.json()["next_after_user_id"])

        invalid_limit = self.client.get("/v1/admin/users", params={"limit": "101"})
        unknown_query = self.client.get("/v1/admin/users", params={"offset": "20"})
        self.assertEqual(422, invalid_limit.status_code)
        self.assertEqual(422, unknown_query.status_code)
        self.assertEqual("request_validation_failed", unknown_query.json()["code"])

    def test_typed_and_unknown_failures_use_safe_error_envelopes(self) -> None:
        cases = (
            (AdminUserEmailConflict(SECRET), 409, "user_email_conflict"),
            (AdminUserIdConflict(SECRET), 409, "user_id_conflict"),
            (AdminUsersUnavailable(SECRET), 503, "admin_users_unavailable"),
            (AdminUsersServiceError(SECRET), 500, "admin_users_failed"),
            (RuntimeError(SECRET), 500, "admin_users_failed"),
        )
        for error, expected_status, expected_code in cases:
            with self.subTest(error=type(error).__name__):
                self.service.error = error
                response = self.client.post("/v1/admin/users", json=_payload())
                self.assertEqual(expected_status, response.status_code)
                self.assertEqual(expected_code, response.json()["code"])
                self.assertEqual({"code", "detail"}, set(response.json()))
                self.assertNotIn(SECRET, response.text)

    def test_openapi_exposes_server_owned_fields_only_in_response(self) -> None:
        document = self.client.get("/openapi.json").json()
        operation = document["paths"]["/v1/admin/users"]["post"]
        request_ref = operation["requestBody"]["content"]["application/json"]["schema"][
            "$ref"
        ]
        request_schema = document["components"]["schemas"][request_ref.rsplit("/", 1)[-1]]

        self.assertNotIn("tenant_id", request_schema["properties"])
        self.assertNotIn("user_id", request_schema["properties"])
        self.assertNotIn("email_normalized", request_schema["properties"])
        self.assertNotIn("revision", request_schema["properties"])
        for method in ("get", "post"):
            with self.subTest(method=method):
                response = document["paths"]["/v1/admin/users"][method]["responses"][
                    "403"
                ]
                self.assertEqual(
                    "#/components/schemas/ApiErrorResponse",
                    response["content"]["application/json"]["schema"]["$ref"],
                )
        self.assertNotIn(SECRET, json.dumps(document, sort_keys=True))

    def test_production_disables_local_admin_even_with_valid_bearer(self) -> None:
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.PRODUCTION,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
            }
        )
        with TestClient(
            create_app(settings=settings, admin_users_service=self.service),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            response = client.get("/v1/admin/users")
        self.assertEqual(403, response.status_code)
        self.assertEqual("forbidden", response.json()["code"])
        self.assertEqual([], self.service.list_calls)


if __name__ == "__main__":
    unittest.main()
