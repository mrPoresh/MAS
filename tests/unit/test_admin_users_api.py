from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime
from decimal import Decimal

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.admin_config_mutations import build_admin_config_execution
from intent_platform.application.admin_users import (
    AdminUserEmailConflict,
    AdminUserIdConflict,
    AdminUserMutationConflict,
    AdminUsersForbidden,
    AdminUsersServiceError,
    AdminUsersUnavailable,
    NewTestUser,
    UserMutationOutcome,
    deterministic_admin_user_id,
)
from intent_platform.domain.admin_config_mutations import (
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
from intent_platform.storage.identity import UserRecord, UserRecordPage

NOW = datetime(2026, 8, 17, 18, 30, tzinfo=UTC)
SECRET = "mongodb://admin-user:admin-password@mongo.internal:27017/"
TOKEN = "admin-users-tester-token-at-least-32-characters"
OWNER_TOKEN = "admin-users-owner-token-at-least-32-characters"
IDEMPOTENCY_KEY = "create-admin-user-1"


class _AdminUsersService:
    def __init__(self) -> None:
        self.create_calls: list[tuple[AdminConfigPrincipal, NewTestUser, str, datetime]] = []
        self.list_calls: list[tuple[str, str | None, int]] = []
        self.error: Exception | None = None
        self.receipt_status = ReceiptStatus.COMPLETED

    def create_user(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewTestUser,
        idempotency_key: str,
        now: datetime,
    ) -> UserMutationOutcome:
        if self.error is not None:
            raise self.error
        if principal.role != AdminConfigRole.OWNER:
            raise AdminUsersForbidden("owner role is required")
        self.create_calls.append((principal, draft, idempotency_key, now))
        user_id = deterministic_admin_user_id(
            tenant_id=principal.tenant_id,
            idempotency_key=idempotency_key,
        )
        execution = build_admin_config_execution(
            principal=principal,
            operation=AdminConfigOperation.CREATE,
            target=AdminConfigTargetRef(
                tenant_id=principal.tenant_id,
                resource_kind=AdminConfigResourceKind.USER,
                resource_id=user_id,
            ),
            expected_revision=0,
            desired_state=None,
            payload_fingerprint=fingerprint_text(draft.canonical_fingerprint()),
            idempotency_key=idempotency_key,
            now=now,
        )
        record = _record(tenant_id=principal.tenant_id, user_id=user_id)
        completed = self.receipt_status == ReceiptStatus.COMPLETED
        command_ref = execution.command.to_ref()
        return UserMutationOutcome(
            receipt=AdminConfigReceipt(
                receipt_id=expected_admin_config_receipt_id(
                    tenant_id=principal.tenant_id,
                    command_ref=command_ref,
                ),
                tenant_id=principal.tenant_id,
                command_ref=command_ref,
                operation=execution.command.operation,
                target=execution.command.target,
                idempotency_key=idempotency_key,
                status=self.receipt_status,
                before_revision=0,
                after_revision=1 if completed else 0,
                result_fingerprint=(record.canonical_fingerprint() if completed else None),
                result_code=(
                    "admin_user_create_completed"
                    if completed
                    else "admin_user_email_already_exists"
                ),
                completed_at=now,
            ),
            user=record if completed else None,
        )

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


def _record(
    *,
    tenant_id: str,
    user_id: str = "user-generated-1",
    is_active: bool = True,
) -> UserRecord:
    return UserRecord(
        tenant_id=tenant_id,
        user_id=user_id,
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


def _settings(*, env: RuntimeEnvironment = RuntimeEnvironment.TEST) -> AppSettings:
    return AppSettings.model_validate(
        {
            "env": env,
            "tenants": ("tenant-a", "tenant-b"),
            "local_ingress_token": TOKEN,
            "local_admin_owner_token": OWNER_TOKEN,
        }
    )


class AdminUsersApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _AdminUsersService()
        self.app = create_app(
            settings=_settings(),
            admin_users_service=self.service,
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

    def test_create_uses_owner_principal_and_returns_receipt_backed_user(self) -> None:
        response = self.client.post("/v1/admin/users", json=_payload())

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("completed", body["receipt"]["status"])
        self.assertEqual(IDEMPOTENCY_KEY, body["receipt"]["idempotency_key"])
        self.assertEqual("tenant-a", body["user"]["tenant_id"])
        self.assertEqual("customer@example.test", body["user"]["email"])
        self.assertEqual("1250.50", body["user"]["turnover"])
        principal, draft, idempotency_key, now = self.service.create_calls[0]
        self.assertEqual("tenant-a", principal.tenant_id)
        self.assertEqual(AdminConfigRole.OWNER, principal.role)
        self.assertEqual("customer@example.test", draft.email)
        self.assertEqual(IDEMPOTENCY_KEY, idempotency_key)
        self.assertEqual(NOW, now)

    def test_non_completed_receipt_never_claims_a_user(self) -> None:
        self.service.receipt_status = ReceiptStatus.FAILED
        response = self.client.post("/v1/admin/users", json=_payload())

        self.assertEqual(200, response.status_code)
        self.assertEqual("failed", response.json()["receipt"]["status"])
        self.assertIsNone(response.json()["user"])

    def test_missing_idempotency_and_body_authority_are_rejected(self) -> None:
        with TestClient(
            self.app,
            headers={
                "Authorization": f"Bearer {OWNER_TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            missing = client.post("/v1/admin/users", json=_payload())
        forged = self.client.post(
            "/v1/admin/users",
            json=_payload(tenant_id="tenant-b", role="owner", actor_id="attacker"),
        )

        self.assertEqual(422, missing.status_code)
        self.assertEqual(422, forged.status_code)
        self.assertEqual([], self.service.create_calls)

    def test_tester_token_cannot_mutate_and_authority_headers_are_rejected(self) -> None:
        tester = self.client.post(
            "/v1/admin/users",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json=_payload(),
        )
        forged_header = self.client.post(
            "/v1/admin/users",
            headers={"X-MAS-Admin-Role": "owner"},
            json=_payload(),
        )

        self.assertEqual(403, tester.status_code)
        self.assertEqual(400, forged_header.status_code)
        self.assertEqual([], self.service.create_calls)

    def test_admin_writes_stop_at_an_unserved_tenant(self) -> None:
        response = self.client.post(
            "/v1/admin/users",
            headers={"X-MAS-Tenant-ID": "tenat-a"},
            json=_payload(),
        )
        self.assertEqual(403, response.status_code)
        self.assertEqual([], self.service.create_calls)

    def test_list_remains_tenant_scoped_and_bounded(self) -> None:
        response = self.client.get(
            "/v1/admin/users",
            params={"limit": "25", "after_user_id": "user-20"},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual([("tenant-a", "user-20", 25)], self.service.list_calls)
        self.assertFalse(response.json()["items"][0]["is_active"])

        self.assertEqual(
            422,
            self.client.get("/v1/admin/users", params={"limit": "101"}).status_code,
        )

    def test_typed_and_unknown_failures_use_safe_error_envelopes(self) -> None:
        cases = (
            (AdminUserEmailConflict(SECRET), 409, "user_email_conflict"),
            (AdminUserIdConflict(SECRET), 409, "user_id_conflict"),
            (
                AdminUserMutationConflict(SECRET),
                409,
                "admin_config_mutation_conflict",
            ),
            (AdminUsersForbidden(SECRET), 403, "admin_config_owner_required"),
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
                self.assertNotIn(SECRET, response.text)

    def test_openapi_exposes_idempotency_and_receipt_not_authority_fields(self) -> None:
        document = self.client.get("/openapi.json").json()
        operation = document["paths"]["/v1/admin/users"]["post"]
        request_ref = operation["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        request_schema = document["components"]["schemas"][request_ref.rsplit("/", 1)[-1]]
        self.assertNotIn("tenant_id", request_schema["properties"])
        self.assertNotIn("role", request_schema["properties"])
        parameters = {item["name"] for item in operation["parameters"]}
        self.assertIn("Idempotency-Key", parameters)
        response_ref = operation["responses"]["200"]["content"]["application/json"]["schema"][
            "$ref"
        ]
        self.assertTrue(response_ref.endswith("/AdminUserMutationResponse"))
        self.assertNotIn(SECRET, json.dumps(document, sort_keys=True))

    def test_production_disables_local_admin_even_with_owner_bearer(self) -> None:
        with TestClient(
            create_app(settings=_settings(env=RuntimeEnvironment.PRODUCTION)),
            headers={
                "Authorization": f"Bearer {OWNER_TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            response = client.get("/v1/admin/users")
        self.assertEqual(403, response.status_code)


if __name__ == "__main__":
    unittest.main()
