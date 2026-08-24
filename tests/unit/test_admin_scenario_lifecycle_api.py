from __future__ import annotations

import unittest
from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.scenario_lifecycle_routes import add_scenario_lifecycle_routes
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.scenario_lifecycle import ScenarioLifecycleRejected
from intent_platform.application.scenario_versions import (
    ScenarioRuntimeLane,
    ScenarioVersionPage,
    ScenarioVersionProvenance,
    ScenarioVersionRecord,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.context import DependencyLock
from intent_platform.domain.enums import IntentId, ReceiptStatus
from intent_platform.domain.scenario_authoring import (
    ScenarioCompilation,
    ScenarioCompilationAudit,
    ScenarioCompilationDiagnostic,
    ScenarioCompilationDiagnosticCode,
    ScenarioCompilationStatus,
    ScenarioDraft,
)
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioAdminRole,
    ScenarioLifecycleArtifactRef,
    ScenarioLifecycleOperation,
    ScenarioLifecycleReceipt,
    expected_scenario_receipt_id,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

NOW = datetime(2026, 8, 24, 16, 0, tzinfo=UTC)
TOKEN = "admin-scenario-lifecycle-test-token-at-least-32-characters"
OWNER_TOKEN = "admin-scenario-owner-test-token-at-least-32-characters"
TESTER_TOKEN = "admin-scenario-tester-test-token-at-least-32-characters"


def ref(kind: str, definition_id: str, version: str = "1.0.0") -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version=version,
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:{version}"),
    )


class Context:
    def __init__(self, role: ScenarioAdminRole) -> None:
        self._principal = ScenarioAdminPrincipal(
            tenant_id="tenant-a",
            actor_id="admin-1",
            role=role,
            authenticator_ref=ref("authenticator", "local-admin"),
            authenticated_at=NOW,
        )

    def scenario_principal(self) -> ScenarioAdminPrincipal:
        return self._principal


class Compiler:
    def __init__(self) -> None:
        self.reject = False
        self.calls: list[tuple[str, ScenarioDraft, datetime]] = []

    def catalog_for(self, tenant_id: str):  # pragma: no cover - route does not use it
        del tenant_id
        raise AssertionError("catalog should not be read by lifecycle routes")

    def compile(
        self,
        *,
        tenant_id: str,
        draft: ScenarioDraft,
        created_at: datetime,
    ) -> ScenarioCompilation:
        self.calls.append((tenant_id, draft, created_at))
        compiler_ref = ref("scenario-compiler", "bounded")
        audit = ScenarioCompilationAudit(
            compilation_id="compilation-1",
            tenant_id=tenant_id,
            compiler_ref=compiler_ref,
            base_profile_id=draft.base_profile_id,
            draft_fingerprint=draft.canonical_fingerprint(),
            catalog_fingerprint=fingerprint_text("catalog"),
            created_at=created_at,
        )
        if self.reject:
            return ScenarioCompilation(
                status=ScenarioCompilationStatus.REJECTED,
                audit_trace=audit,
                diagnostics=(
                    ScenarioCompilationDiagnostic(
                        code=ScenarioCompilationDiagnosticCode.UNSUPPORTED_INTENT,
                        path=("supported_intents",),
                        message="unsupported intent",
                    ),
                ),
            )
        scenario_ref = ref("scenario", draft.definition_id, draft.version)
        return ScenarioCompilation(
            status=ScenarioCompilationStatus.COMPILED,
            audit_trace=audit,
            scenario=ScenarioDefinition(
                tenant_id=tenant_id,
                scenario_ref=scenario_ref,
                lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
                publication_status=ScenarioPublicationStatus.DRAFT,
                supported_intents=draft.supported_intents,
                dependency_lock=DependencyLock(
                    scenario=scenario_ref,
                    prompt_bundle=ref("prompt", "understand"),
                    model_profile=ref("model", "profile"),
                ),
            ),
        )


class Lifecycle:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ScenarioAdminPrincipal, str]] = []
        self.error: Exception | None = None
        self.records: dict[VersionedRef, ScenarioVersionRecord] = {}
        self.receipts: dict[tuple[str, str], ScenarioLifecycleReceipt] = {}
        self.failure_codes: dict[str, str] = {}

    def create_draft(self, *, principal, definition, idempotency_key, now):
        replay = self.receipts.get(("create_draft", idempotency_key))
        if replay is not None:
            return replay
        record = self._record(
            definition=definition,
            revision=1,
            lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
            publication_status=ScenarioPublicationStatus.DRAFT,
            now=now,
        )
        return self._result(
            "create_draft",
            principal,
            idempotency_key,
            record=record,
            before_revision=0,
        )

    def publish(self, *, principal, scenario_ref, expected_revision, idempotency_key, now):
        return self._transition_result(
            "publish",
            principal=principal,
            scenario_ref=scenario_ref,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            now=now,
        )

    def activate(self, **kwargs):
        return self._transition_result("activate", **kwargs)

    def rollback(self, **kwargs):
        return self._transition_result("rollback", **kwargs)

    def revoke(self, **kwargs):
        return self._transition_result("revoke", **kwargs)

    def get_version(self, *, principal, scenario_ref):
        del principal
        return self.records[scenario_ref]

    def list_versions(self, *, principal, after_scenario_ref, limit):
        del after_scenario_ref, limit
        if self.error is not None:
            raise self.error
        return ScenarioVersionPage(
            tenant_id=principal.tenant_id,
            lane=ScenarioRuntimeLane.READ,
        )

    def get_active_assignment(self, *, principal):
        del principal
        return None

    def _result(
        self,
        operation: str,
        principal: ScenarioAdminPrincipal,
        idempotency_key: str,
        *,
        record: ScenarioVersionRecord,
        before_revision: int,
    ) -> ScenarioLifecycleReceipt:
        if self.error is not None:
            raise self.error
        self.calls.append((operation, principal, idempotency_key))
        command_ref = ScenarioLifecycleArtifactRef(
            artifact_id=f"command-{operation}",
            artifact_kind="scenario_lifecycle_command",
            tenant_id=principal.tenant_id,
            fingerprint=fingerprint_text(f"command:{operation}"),
        )
        lifecycle_operation = ScenarioLifecycleOperation(operation)
        receipt = ScenarioLifecycleReceipt(
            receipt_id=expected_scenario_receipt_id(
                tenant_id=principal.tenant_id,
                command_ref=command_ref,
            ),
            tenant_id=principal.tenant_id,
            command_ref=command_ref,
            operation=lifecycle_operation,
            scenario_ref=record.scenario_ref,
            idempotency_key=idempotency_key,
            status=ReceiptStatus.COMPLETED,
            before_revision=before_revision,
            after_revision=record.state_revision,
            result_fingerprint=record.canonical_fingerprint(),
            result_code=f"scenario_{operation}",
            completed_at=NOW,
        )
        self.receipts[(operation, idempotency_key)] = receipt
        return receipt

    def _transition_result(
        self,
        operation: str,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        now: datetime,
    ) -> ScenarioLifecycleReceipt:
        replay = self.receipts.get((operation, idempotency_key))
        if replay is not None:
            return replay
        failure_code = self.failure_codes.get(operation)
        if failure_code is not None:
            return self._failed_result(
                operation,
                principal=principal,
                scenario_ref=scenario_ref,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                result_code=failure_code,
            )
        lifecycle_status, publication_status = {
            "publish": (
                ScenarioLifecycleStatus.INACTIVE,
                ScenarioPublicationStatus.PUBLISHED,
            ),
            "activate": (
                ScenarioLifecycleStatus.ACTIVE,
                ScenarioPublicationStatus.PUBLISHED,
            ),
            "rollback": (
                ScenarioLifecycleStatus.ACTIVE,
                ScenarioPublicationStatus.PUBLISHED,
            ),
            "revoke": (
                ScenarioLifecycleStatus.REVOKED,
                ScenarioPublicationStatus.PUBLISHED,
            ),
        }[operation]
        existing = self.records.get(scenario_ref)
        definition = (
            existing.definition
            if existing is not None
            else _definition_for(principal.tenant_id, scenario_ref)
        )
        record = self._record(
            definition=definition,
            revision=expected_revision + 1,
            lifecycle_status=lifecycle_status,
            publication_status=publication_status,
            now=now,
        )
        return self._result(
            operation,
            principal,
            idempotency_key,
            record=record,
            before_revision=expected_revision,
        )

    def _failed_result(
        self,
        operation: str,
        *,
        principal: ScenarioAdminPrincipal,
        scenario_ref: VersionedRef,
        expected_revision: int,
        idempotency_key: str,
        result_code: str,
    ) -> ScenarioLifecycleReceipt:
        self.calls.append((operation, principal, idempotency_key))
        command_ref = ScenarioLifecycleArtifactRef(
            artifact_id=f"command-{operation}",
            artifact_kind="scenario_lifecycle_command",
            tenant_id=principal.tenant_id,
            fingerprint=fingerprint_text(f"command:{operation}"),
        )
        receipt = ScenarioLifecycleReceipt(
            receipt_id=expected_scenario_receipt_id(
                tenant_id=principal.tenant_id,
                command_ref=command_ref,
            ),
            tenant_id=principal.tenant_id,
            command_ref=command_ref,
            operation=ScenarioLifecycleOperation(operation),
            scenario_ref=scenario_ref,
            idempotency_key=idempotency_key,
            status=ReceiptStatus.FAILED,
            before_revision=expected_revision,
            after_revision=expected_revision,
            result_fingerprint=None,
            result_code=result_code,
            completed_at=NOW,
        )
        self.receipts[(operation, idempotency_key)] = receipt
        return receipt

    def _record(
        self,
        *,
        definition: ScenarioDefinition,
        revision: int,
        lifecycle_status: ScenarioLifecycleStatus,
        publication_status: ScenarioPublicationStatus,
        now: datetime,
    ) -> ScenarioVersionRecord:
        existing = self.records.get(definition.scenario_ref)
        record = ScenarioVersionRecord(
            tenant_id=definition.tenant_id,
            lane=ScenarioRuntimeLane.READ,
            provenance=ScenarioVersionProvenance.AUTHORITY_FREE,
            definition=definition,
            definition_fingerprint=definition.canonical_fingerprint(),
            lifecycle_status=lifecycle_status,
            publication_status=publication_status,
            state_revision=revision,
            created_at=existing.created_at if existing is not None else now,
            updated_at=now,
        )
        self.records[definition.scenario_ref] = record
        return record


def _definition_for(tenant_id: str, scenario_ref: VersionedRef) -> ScenarioDefinition:
    return ScenarioDefinition(
        tenant_id=tenant_id,
        scenario_ref=scenario_ref,
        lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
        publication_status=ScenarioPublicationStatus.DRAFT,
        supported_intents=(IntentId.GREETING,),
        dependency_lock=DependencyLock(
            scenario=scenario_ref,
            prompt_bundle=ref("prompt", "understand"),
            model_profile=ref("model", "profile"),
        ),
    )


def payload() -> dict[str, object]:
    return {
        "definition_id": "support",
        "version": "1.0.0",
        "base_profile_id": "default-read-only",
        "supported_intents": ["greeting"],
        "read_bindings": [],
    }


def settings() -> AppSettings:
    return AppSettings.model_validate(
        {
            "env": RuntimeEnvironment.TEST,
            "tenants": ("tenant-a", "tenant-b"),
            "local_ingress_token": TOKEN,
            "local_admin_owner_token": OWNER_TOKEN,
        }
    )


class AdminScenarioLifecycleApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.compiler = Compiler()
        self.lifecycle = Lifecycle()
        app = FastAPI()
        add_scenario_lifecycle_routes(
            app.router,
            auth=lambda: Context(ScenarioAdminRole.TESTER),
            lifecycle=lambda: self.lifecycle,
            compiler=lambda: self.compiler,
            clock=lambda: (lambda: NOW),
        )
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()

    def test_create_recompiles_server_side_and_uses_authenticated_principal(self) -> None:
        response = self.client.post(
            "/scenario-editor/drafts",
            headers={"Idempotency-Key": "draft-1"},
            json=payload(),
        )

        self.assertEqual(201, response.status_code, response.text)
        self.assertEqual("completed", response.json()["receipt"]["status"])
        self.assertEqual("tenant-a", self.compiler.calls[0][0])
        operation, actor, key = self.lifecycle.calls[0]
        self.assertEqual("create_draft", operation)
        self.assertEqual(ScenarioAdminRole.TESTER, actor.role)
        self.assertEqual("draft-1", key)
        body = response.json()
        self.assertEqual(1, body["version"]["state_revision"])
        self.assertEqual(
            body["receipt"]["result_fingerprint"],
            body["version"]["record_fingerprint"],
        )

    def test_missing_idempotency_and_client_authority_are_rejected(self) -> None:
        missing = self.client.post("/scenario-editor/drafts", json=payload())
        crossed = payload() | {"tenant_id": "tenant-b", "role": "owner"}
        authority = self.client.post(
            "/scenario-editor/drafts",
            headers={"Idempotency-Key": "draft-2"},
            json=crossed,
        )

        self.assertEqual(422, missing.status_code)
        self.assertEqual(422, authority.status_code)
        self.assertEqual([], self.compiler.calls)

    def test_completed_replay_returns_the_exact_receipt_time_version_snapshot(self) -> None:
        first = self.client.post(
            "/scenario-editor/drafts",
            headers={"Idempotency-Key": "draft-replay"},
            json=payload(),
        )
        self.assertEqual(201, first.status_code, first.text)
        scenario_ref = ref("scenario", "support")
        created = self.lifecycle.records[scenario_ref]
        self.lifecycle.records[scenario_ref] = ScenarioVersionRecord.model_validate(
            created.model_dump(mode="python")
            | {
                "publication_status": ScenarioPublicationStatus.PUBLISHED,
                "state_revision": 2,
            }
        )

        replay = self.client.post(
            "/scenario-editor/drafts",
            headers={"Idempotency-Key": "draft-replay"},
            json=payload(),
        )

        self.assertEqual(201, replay.status_code, replay.text)
        self.assertEqual(first.json()["receipt"], replay.json()["receipt"])
        self.assertEqual(first.json()["version"], replay.json()["version"])

    def test_rejected_compile_cannot_reach_durable_lifecycle(self) -> None:
        self.compiler.reject = True
        response = self.client.post(
            "/scenario-editor/drafts",
            headers={"Idempotency-Key": "draft-rejected"},
            json=payload(),
        )

        self.assertEqual(400, response.status_code, response.text)
        self.assertEqual("scenario_lifecycle_rejected", response.json()["code"])
        self.assertEqual([], self.lifecycle.calls)

    def test_owner_transition_passes_exact_ref_revision_and_idempotency(self) -> None:
        owner_app = FastAPI()
        add_scenario_lifecycle_routes(
            owner_app.router,
            auth=lambda: Context(ScenarioAdminRole.OWNER),
            lifecycle=lambda: self.lifecycle,
            compiler=lambda: self.compiler,
            clock=lambda: (lambda: NOW),
        )
        scenario_ref = ref("scenario", "support")
        with TestClient(owner_app) as client:
            response = client.post(
                "/scenario-editor/publish",
                headers={"Idempotency-Key": "publish-1"},
                json={
                    "scenario_ref": scenario_ref.model_dump(mode="json"),
                    "expected_revision": 1,
                },
            )

        self.assertEqual(200, response.status_code, response.text)
        operation, actor, key = self.lifecycle.calls[0]
        self.assertEqual("publish", operation)
        self.assertEqual(ScenarioAdminRole.OWNER, actor.role)
        self.assertEqual("publish-1", key)
        body = response.json()
        self.assertEqual(2, body["version"]["state_revision"])
        self.assertEqual(
            body["receipt"]["result_fingerprint"],
            body["version"]["record_fingerprint"],
        )

    def test_direction_failures_are_definitive_receipts_without_a_version(self) -> None:
        self.lifecycle.failure_codes = {
            "activate": "scenario_activation_direction_invalid",
            "rollback": "scenario_rollback_direction_invalid",
        }
        owner_app = FastAPI()
        add_scenario_lifecycle_routes(
            owner_app.router,
            auth=lambda: Context(ScenarioAdminRole.OWNER),
            lifecycle=lambda: self.lifecycle,
            compiler=lambda: self.compiler,
            clock=lambda: (lambda: NOW),
        )
        scenario_ref = ref("scenario", "support")
        with TestClient(owner_app) as client:
            responses = {
                operation: client.post(
                    f"/scenario-editor/{operation}",
                    headers={"Idempotency-Key": f"{operation}-wrong-direction"},
                    json={
                        "scenario_ref": scenario_ref.model_dump(mode="json"),
                        "expected_revision": 2,
                    },
                )
                for operation in ("activate", "rollback")
            }

        for operation, response in responses.items():
            with self.subTest(operation=operation):
                self.assertEqual(200, response.status_code, response.text)
                self.assertEqual("failed", response.json()["receipt"]["status"])
                self.assertIsNone(response.json()["version"])

    def test_service_error_is_typed_and_does_not_leak(self) -> None:
        self.lifecycle.error = ScenarioLifecycleRejected("secret-provider-detail")
        response = self.client.get("/scenario-editor/versions")

        self.assertEqual(400, response.status_code, response.text)
        self.assertEqual("scenario_lifecycle_rejected", response.json()["code"])
        self.assertNotIn("secret-provider-detail", response.text)


class ComposedAdminScenarioLifecycleApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.compiler = Compiler()
        self.lifecycle = Lifecycle()
        self.client = TestClient(
            create_app(
                settings=settings(),
                admin_scenario_editor_service=self.compiler,
                admin_scenario_lifecycle_service=self.lifecycle,
                clock=lambda: NOW,
            ),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        )

    def tearDown(self) -> None:
        self.client.close()

    def test_ingress_fallback_derives_fixed_tester_principal(self) -> None:
        response = self.client.post(
            "/v1/admin/scenario-editor/drafts",
            headers={"Idempotency-Key": "draft-composed-1"},
            json=payload(),
        )

        self.assertEqual(201, response.status_code, response.text)
        _, principal, _ = self.lifecycle.calls[0]
        self.assertEqual("tenant-a", principal.tenant_id)
        self.assertEqual("local-admin-tester", principal.actor_id)
        self.assertEqual(ScenarioAdminRole.TESTER, principal.role)
        self.assertEqual(
            "local-ingress-admin-tester-fallback",
            principal.authenticator_ref.definition_id,
        )
        self.assertEqual(NOW, principal.authenticated_at)

    def test_owner_role_comes_only_from_separate_server_credential(self) -> None:
        scenario_ref = ref("scenario", "support")
        owner = self.client.post(
            "/v1/admin/scenario-editor/publish",
            headers={
                "Authorization": f"Bearer {OWNER_TOKEN}",
                "Idempotency-Key": "publish-composed-1",
            },
            json={
                "scenario_ref": scenario_ref.model_dump(mode="json"),
                "expected_revision": 1,
            },
        )
        forged = self.client.post(
            "/v1/admin/scenario-editor/publish",
            headers={"Idempotency-Key": "publish-composed-2"},
            json={
                "scenario_ref": scenario_ref.model_dump(mode="json"),
                "expected_revision": 1,
                "role": "owner",
            },
        )

        self.assertEqual(200, owner.status_code, owner.text)
        principal = self.lifecycle.calls[0][1]
        self.assertEqual("local-admin-owner", principal.actor_id)
        self.assertEqual(ScenarioAdminRole.OWNER, principal.role)
        self.assertEqual(
            "local-admin-owner-bearer",
            principal.authenticator_ref.definition_id,
        )
        self.assertEqual(422, forged.status_code, forged.text)
        self.assertEqual(1, len(self.lifecycle.calls))

    def test_authority_headers_are_rejected_and_cannot_elevate_ingress(self) -> None:
        scenario_ref = ref("scenario", "support")
        forged = self.client.post(
            "/v1/admin/scenario-editor/publish",
            headers={
                "Idempotency-Key": "publish-forged-header",
                "X-MAS-Admin-Actor-ID": "attacker",
                "X-MAS-Admin-Role": "owner",
            },
            json={
                "scenario_ref": scenario_ref.model_dump(mode="json"),
                "expected_revision": 1,
            },
        )

        self.assertEqual(400, forged.status_code, forged.text)
        self.assertEqual([], self.lifecycle.calls)

    def test_ingress_credential_never_falls_back_to_owner(self) -> None:
        scenario_ref = ref("scenario", "support")
        ingress_only = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a",),
                "local_ingress_token": TOKEN,
            }
        )
        with TestClient(
            create_app(
                settings=ingress_only,
                admin_scenario_lifecycle_service=self.lifecycle,
                clock=lambda: NOW,
            ),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            response = client.post(
                "/v1/admin/scenario-editor/publish",
                headers={"Idempotency-Key": "publish-ingress-fallback"},
                json={
                    "scenario_ref": scenario_ref.model_dump(mode="json"),
                    "expected_revision": 1,
                },
            )

        self.assertEqual(200, response.status_code, response.text)
        principal = self.lifecycle.calls[0][1]
        self.assertEqual(ScenarioAdminRole.TESTER, principal.role)
        self.assertEqual("local-admin-tester", principal.actor_id)

    def test_explicit_tester_token_disables_ingress_fallback(self) -> None:
        explicit_settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
                "local_admin_tester_token": TESTER_TOKEN,
                "local_admin_owner_token": OWNER_TOKEN,
            }
        )
        with TestClient(
            create_app(
                settings=explicit_settings,
                admin_scenario_lifecycle_service=self.lifecycle,
                clock=lambda: NOW,
            ),
            headers={"X-MAS-Tenant-ID": "tenant-a"},
        ) as client:
            ingress = client.get(
                "/v1/admin/scenario-editor/versions",
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            tester = client.get(
                "/v1/admin/scenario-editor/versions",
                headers={"Authorization": f"Bearer {TESTER_TOKEN}"},
            )

        self.assertEqual(401, ingress.status_code, ingress.text)
        self.assertEqual(200, tester.status_code, tester.text)

    def test_uncomposed_lifecycle_fails_closed(self) -> None:
        with TestClient(
            create_app(settings=settings(), clock=lambda: NOW),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            response = client.get("/v1/admin/scenario-editor/versions")

        self.assertEqual(503, response.status_code, response.text)
        self.assertEqual("scenario_lifecycle_unavailable", response.json()["code"])


if __name__ == "__main__":
    unittest.main()
