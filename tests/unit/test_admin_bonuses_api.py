from __future__ import annotations

import unittest
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.dependencies import require_local_admin_context
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.admin_bonuses import (
    AdminBonusConflict,
    AdminBonusesForbidden,
    AdminBonusesRejected,
    AdminBonusesServiceError,
    AdminBonusesUnavailable,
    BonusMutationOutcome,
    NewBonus,
)
from intent_platform.application.admin_config_mutations import (
    build_admin_config_execution,
    state_payload_fingerprint,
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
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.storage.business_models import BonusRecord, BonusRecordPage

NOW = datetime(2026, 8, 24, 18, 30, tzinfo=UTC)
TOKEN = "admin-bonuses-test-token-at-least-32-characters"
AUTHENTICATOR = VersionedRef(
    kind="authenticator",
    definition_id="server-owned-owner-token",
    version="1.0.0",
    fingerprint=fingerprint_text("authenticator:server-owned-owner-token:1.0.0"),
)


def _principal(*, tenant_id: str = "tenant-a") -> AdminConfigPrincipal:
    return AdminConfigPrincipal(
        tenant_id=tenant_id,
        actor_id="local-admin-owner",
        role=AdminConfigRole.OWNER,
        authenticator_ref=AUTHENTICATOR,
        authenticated_at=NOW,
    )


class _AdminContext:
    tenant_id = "tenant-a"

    def admin_config_principal(self) -> AdminConfigPrincipal:
        return _principal()


def _record(
    *,
    tenant_id: str,
    bonus_id: str = "bonus-welcome",
    active: bool = True,
    revision: int = 1,
) -> BonusRecord:
    return BonusRecord(
        tenant_id=tenant_id,
        bonus_id=bonus_id,
        country="PL",
        required_roles=("vip",),
        active=active,
        revision=revision,
    )


def _outcome(
    *,
    principal: AdminConfigPrincipal,
    operation: AdminConfigOperation,
    idempotency_key: str,
    bonus_id: str,
    active: bool,
    expected_revision: int,
    status: ReceiptStatus = ReceiptStatus.COMPLETED,
) -> BonusMutationOutcome:
    bonus = _record(
        tenant_id=principal.tenant_id,
        bonus_id=bonus_id,
        active=active,
        revision=(1 if operation == AdminConfigOperation.CREATE else expected_revision + 1),
    )
    execution = build_admin_config_execution(
        principal=principal,
        operation=operation,
        target=AdminConfigTargetRef(
            tenant_id=principal.tenant_id,
            resource_kind=AdminConfigResourceKind.BONUS,
            resource_id=bonus_id,
        ),
        expected_revision=(0 if operation == AdminConfigOperation.CREATE else expected_revision),
        desired_state=(None if operation == AdminConfigOperation.CREATE else active),
        payload_fingerprint=(
            bonus.canonical_fingerprint()
            if operation == AdminConfigOperation.CREATE
            else state_payload_fingerprint(operation=operation, state=active)
        ),
        idempotency_key=idempotency_key,
        now=NOW,
    )
    before = 0 if operation == AdminConfigOperation.CREATE else expected_revision
    completed = status == ReceiptStatus.COMPLETED
    receipt = AdminConfigReceipt(
        receipt_id=expected_admin_config_receipt_id(
            tenant_id=principal.tenant_id,
            command_ref=execution.command.to_ref(),
        ),
        tenant_id=principal.tenant_id,
        command_ref=execution.command.to_ref(),
        operation=operation,
        target=execution.command.target,
        idempotency_key=idempotency_key,
        status=status,
        before_revision=before,
        after_revision=before + 1 if completed else before,
        result_fingerprint=bonus.canonical_fingerprint() if completed else None,
        result_code="bonus_mutation_completed" if completed else "bonus_revision_stale",
        completed_at=NOW,
    )
    return BonusMutationOutcome(receipt=receipt, bonus=bonus if completed else None)


class _AdminBonusesService:
    def __init__(self) -> None:
        self.create_calls: list[tuple[AdminConfigPrincipal, NewBonus, str, datetime]] = []
        self.list_calls: list[tuple[str, str | None, int]] = []
        self.active_calls: list[
            tuple[AdminConfigPrincipal, str, bool, int, str, datetime]
        ] = []
        self.error: Exception | None = None
        self.next_status = ReceiptStatus.COMPLETED

    def create_bonus(
        self,
        *,
        principal: AdminConfigPrincipal,
        draft: NewBonus,
        idempotency_key: str,
        now: datetime,
    ) -> BonusMutationOutcome:
        self.create_calls.append((principal, draft, idempotency_key, now))
        if self.error is not None:
            raise self.error
        return _outcome(
            principal=principal,
            operation=AdminConfigOperation.CREATE,
            idempotency_key=idempotency_key,
            bonus_id=draft.bonus_id,
            active=draft.active,
            expected_revision=0,
            status=self.next_status,
        )

    def set_bonus_active(
        self,
        *,
        principal: AdminConfigPrincipal,
        bonus_id: str,
        active: bool,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> BonusMutationOutcome:
        self.active_calls.append(
            (principal, bonus_id, active, expected_revision, idempotency_key, now)
        )
        if self.error is not None:
            raise self.error
        return _outcome(
            principal=principal,
            operation=AdminConfigOperation.SET_ACTIVE,
            idempotency_key=idempotency_key,
            bonus_id=bonus_id,
            active=active,
            expected_revision=expected_revision,
            status=self.next_status,
        )

    def list_bonuses(
        self,
        *,
        tenant_id: str,
        after_bonus_id: str | None,
        limit: int,
    ) -> BonusRecordPage:
        self.list_calls.append((tenant_id, after_bonus_id, limit))
        if self.error is not None:
            raise self.error
        return BonusRecordPage(
            tenant_id=tenant_id,
            items=(_record(tenant_id=tenant_id),),
            next_after_bonus_id="bonus-welcome",
        )


def _payload(**updates: object) -> dict[str, object]:
    values: dict[str, object] = {
        "bonus_id": "bonus-welcome",
        "country": "pl",
        "required_roles": ["vip"],
        "active": True,
    }
    values.update(updates)
    return values


class AdminBonusesApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _AdminBonusesService()
        self.app = create_app(
            settings=AppSettings.model_validate(
                {
                    "env": RuntimeEnvironment.TEST,
                    "tenants": ("tenant-a", "tenant-b"),
                    "local_ingress_token": TOKEN,
                }
            ),
            admin_bonuses_service=self.service,
            clock=lambda: NOW,
        )
        self.app.dependency_overrides[require_local_admin_context] = _AdminContext
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.client.close()

    def test_create_uses_only_server_authenticated_authority_and_returns_receipt(self) -> None:
        for forged_field, value in (
            ("tenant_id", "tenant-b"),
            ("actor_id", "forged"),
            ("role", "owner"),
        ):
            forged = self.client.post(
                "/v1/admin/bonuses",
                headers={"Idempotency-Key": "forged"},
                json=_payload(**{forged_field: value}),
            )
            self.assertEqual(422, forged.status_code)
        self.assertEqual([], self.service.create_calls)

        response = self.client.post(
            "/v1/admin/bonuses",
            headers={"Idempotency-Key": "create-key"},
            json=_payload(),
        )
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("completed", body["receipt"]["status"])
        self.assertEqual("admin_config_command", body["receipt"]["command_ref"]["artifact_kind"])
        self.assertEqual("tenant-a", body["receipt"]["target"]["tenant_id"])
        self.assertEqual("bonus", body["receipt"]["target"]["resource_kind"])
        self.assertEqual(1, body["bonus"]["revision"])
        principal, draft, key, now = self.service.create_calls[0]
        self.assertEqual("local-admin-owner", principal.actor_id)
        self.assertEqual(AUTHENTICATOR, principal.authenticator_ref)
        self.assertEqual(AdminConfigRole.OWNER, principal.role)
        self.assertEqual(("vip",), draft.required_roles)
        self.assertEqual(("create-key", NOW), (key, now))

    def test_mutations_require_idempotency_and_active_requires_revision(self) -> None:
        missing_key = self.client.post("/v1/admin/bonuses", json=_payload())
        self.assertEqual(422, missing_key.status_code)
        missing_revision = self.client.post(
            "/v1/admin/bonuses/bonus-welcome/active",
            headers={"Idempotency-Key": "active-key"},
            json={"active": False},
        )
        self.assertEqual(422, missing_revision.status_code)
        self.assertEqual([], self.service.create_calls)
        self.assertEqual([], self.service.active_calls)

    def test_active_passes_exact_cas_and_returns_receipt_backed_result(self) -> None:
        response = self.client.post(
            "/v1/admin/bonuses/bonus-welcome/active",
            headers={"Idempotency-Key": "active-key"},
            json={"active": False, "expected_revision": 4},
        )
        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("completed", body["receipt"]["status"])
        self.assertEqual((4, 5), (
            body["receipt"]["before_revision"],
            body["receipt"]["after_revision"],
        ))
        self.assertFalse(body["bonus"]["active"])
        self.assertEqual(5, body["bonus"]["revision"])
        call = self.service.active_calls[0]
        self.assertEqual(("bonus-welcome", False, 4, "active-key", NOW), call[1:])

    def test_non_completed_receipt_is_preserved_and_not_hidden_as_success(self) -> None:
        self.service.next_status = ReceiptStatus.REJECTED_STALE
        response = self.client.post(
            "/v1/admin/bonuses/bonus-welcome/active",
            headers={"Idempotency-Key": "stale-key"},
            json={"active": False, "expected_revision": 4},
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual("rejected_stale", response.json()["receipt"]["status"])
        self.assertEqual("bonus_revision_stale", response.json()["receipt"]["result_code"])
        self.assertIsNone(response.json()["bonus"])

    def test_list_is_tenant_scoped_and_bounded(self) -> None:
        response = self.client.get(
            "/v1/admin/bonuses",
            params={"limit": 10, "after_bonus_id": "bonus-a"},
        )
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual([("tenant-a", "bonus-a", 10)], self.service.list_calls)
        for limit in (0, 101):
            self.assertEqual(
                422,
                self.client.get("/v1/admin/bonuses", params={"limit": limit}).status_code,
            )

    def test_typed_service_failures_are_safely_mapped(self) -> None:
        cases = (
            (AdminBonusConflict("conflict"), 409, "admin_config_mutation_conflict"),
            (AdminBonusesForbidden("forbidden"), 403, "admin_config_owner_required"),
            (AdminBonusesRejected("rejected"), 400, "admin_bonuses_rejected"),
            (AdminBonusesUnavailable("unavailable"), 503, "admin_bonuses_unavailable"),
            (AdminBonusesServiceError("failed"), 500, "admin_bonuses_failed"),
            (RuntimeError("unexpected"), 500, "admin_bonuses_failed"),
        )
        for error, expected_status, expected_code in cases:
            with self.subTest(error=type(error).__name__):
                self.service.error = error
                response = self.client.get("/v1/admin/bonuses")
                self.assertEqual(expected_status, response.status_code)
                self.assertEqual(expected_code, response.json()["code"])

    def test_uncomposed_service_fails_as_unavailable(self) -> None:
        app = create_app(
            settings=AppSettings.model_validate(
                {
                    "env": RuntimeEnvironment.TEST,
                    "tenants": ("tenant-a",),
                    "local_ingress_token": TOKEN,
                }
            )
        )
        app.dependency_overrides[require_local_admin_context] = _AdminContext
        with TestClient(app) as client:
            response = client.get("/v1/admin/bonuses")
        self.assertEqual(503, response.status_code)
        self.assertEqual("admin_bonuses_unavailable", response.json()["code"])


if __name__ == "__main__":
    unittest.main()
