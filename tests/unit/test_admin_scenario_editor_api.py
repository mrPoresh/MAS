from __future__ import annotations

import unittest
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from intent_platform.api.admin_routes import create_admin_router
from intent_platform.api.app import create_app
from intent_platform.api.dependencies import AuthenticatedAdminContext
from intent_platform.api.runtime import _TenantScenarioEditorCompiler
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.default_read_only_scenario import (
    default_read_capabilities,
    default_scenario,
    default_tool_definitions,
    model_profile_ref,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import IntentId
from intent_platform.domain.scenario_authoring import (
    ScenarioCatalogBaseProfile,
    ScenarioCatalogTool,
    ScenarioCompilation,
    ScenarioCompilationAudit,
    ScenarioCompilationDiagnostic,
    ScenarioCompilationDiagnosticCode,
    ScenarioCompilationStatus,
    ScenarioCompilerCatalog,
    ScenarioCompilerCeilings,
    ScenarioDraft,
)
from intent_platform.domain.scenarios import (
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)
TOKEN = "admin-scenario-editor-test-token-at-least-32-characters"


def _ref(kind: str, definition_id: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:v1"),
    )


COMPILER_REF = _ref("scenario-compiler", "bounded-structured")


def _catalog(tenant_id: str) -> ScenarioCompilerCatalog:
    definitions = default_tool_definitions(tenant_id)
    definitions_by_ref = {
        definition.tool_ref: definition for definition in definitions
    }
    capabilities = tuple(
        capability
        for capability in default_read_capabilities()
        if definitions_by_ref[capability.tool_ref].grants_access(
            tenant_id=tenant_id,
            purpose=capability.purpose,
        )
    )
    return ScenarioCompilerCatalog(
        tenant_id=tenant_id,
        compiler_ref=COMPILER_REF,
        base_profiles=(
            ScenarioCatalogBaseProfile(
                profile_id="default-read-only",
                allowed_intents=tuple(IntentId),
                read_capabilities=capabilities,
            ),
        ),
        tools=tuple(
            ScenarioCatalogTool(
                tool_ref=definition.tool_ref,
                input_schema_ref=definition.input_schema_ref,
                output_schema_ref=definition.output_schema_ref,
                input_artifact_kinds=definition.input_artifact_kinds,
                purposes=definition.grants[0].purposes,
            )
            for definition in definitions
        ),
        ceilings=ScenarioCompilerCeilings(
            max_intents_per_run=3,
            max_read_calls_per_run=4,
            max_parallel_reads_per_run=4,
        ),
    )


def _compilation(
    tenant_id: str,
    draft: ScenarioDraft,
    *,
    rejected: bool = False,
) -> ScenarioCompilation:
    audit = ScenarioCompilationAudit(
        compilation_id=f"compile-{draft.canonical_fingerprint()[:24]}",
        tenant_id=tenant_id,
        compiler_ref=COMPILER_REF,
        base_profile_id=draft.base_profile_id,
        draft_fingerprint=draft.canonical_fingerprint(),
        catalog_fingerprint=_catalog(tenant_id).canonical_fingerprint(),
        created_at=NOW,
    )
    if rejected:
        return ScenarioCompilation(
            status=ScenarioCompilationStatus.REJECTED,
            audit_trace=audit,
            diagnostics=(
                ScenarioCompilationDiagnostic(
                    code=ScenarioCompilationDiagnosticCode.DEPENDENCY_CYCLE,
                    path=("read_bindings", "cycle-a"),
                    message="read dependency graph contains a cycle",
                ),
            ),
        )
    return ScenarioCompilation(
        status=ScenarioCompilationStatus.COMPILED,
        audit_trace=audit,
        scenario=default_scenario(tenant_id).model_copy(
            update={
                "lifecycle_status": ScenarioLifecycleStatus.INACTIVE,
                "publication_status": ScenarioPublicationStatus.DRAFT,
            }
        ),
    )


class _ScenarioEditorCompiler:
    def __init__(self) -> None:
        self.catalog_calls: list[str] = []
        self.compile_calls: list[tuple[str, ScenarioDraft, datetime]] = []
        self.error: Exception | None = None
        self.reject = False

    def catalog_for(self, tenant_id: str) -> ScenarioCompilerCatalog:
        self.catalog_calls.append(tenant_id)
        if self.error is not None:
            raise self.error
        return _catalog(tenant_id)

    def compile(
        self,
        *,
        tenant_id: str,
        draft: ScenarioDraft,
        created_at: datetime,
    ) -> ScenarioCompilation:
        self.compile_calls.append((tenant_id, draft, created_at))
        if self.error is not None:
            raise self.error
        return _compilation(tenant_id, draft, rejected=self.reject)


def _payload() -> dict[str, object]:
    definition = default_tool_definitions("tenant-a")[0]
    return {
        "definition_id": "support-flow",
        "version": "1.0.0",
        "base_profile_id": "default-read-only",
        "supported_intents": ["bonus_request"],
        "read_bindings": [
            {
                "binding_id": "bonus-profile",
                "intent_id": "bonus_request",
                "tool_ref": definition.tool_ref.model_dump(mode="json"),
                "purpose": definition.grants[0].purposes[1],
                "input_schema_ref": definition.input_schema_ref.model_dump(mode="json"),
                "output_schema_ref": definition.output_schema_ref.model_dump(mode="json"),
                "argument_artifact_kinds": [],
                "depends_on": [],
                "timeout_ms": 5_000,
                "output_limit_bytes": 64_000,
            }
        ],
    }


def _settings() -> AppSettings:
    return AppSettings.model_validate(
        {
            "env": RuntimeEnvironment.TEST,
            "tenants": ("tenant-a", "tenant-b"),
            "local_ingress_token": TOKEN,
        }
    )


class AdminScenarioEditorApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.compiler = _ScenarioEditorCompiler()
        self.app = create_app(
            settings=_settings(),
            admin_scenario_editor_service=self.compiler,
            clock=lambda: NOW,
        )
        self.client = TestClient(
            self.app,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        )

    def tearDown(self) -> None:
        self.client.close()

    def test_catalog_is_exact_and_scoped_to_the_authenticated_tenant(self) -> None:
        response = self.client.get("/v1/admin/scenario-editor/catalog")

        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(
            _catalog("tenant-a").model_dump(mode="json"),
            response.json(),
        )
        self.assertEqual(["tenant-a"], self.compiler.catalog_calls)

    def test_compile_converts_json_arrays_and_uses_only_authenticated_tenant(self) -> None:
        response = self.client.post(
            "/v1/admin/scenario-editor/compile",
            json=_payload(),
        )

        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("compiled", response.json()["status"])
        self.assertEqual("tenant-a", response.json()["audit_trace"]["tenant_id"])
        tenant_id, draft, created_at = self.compiler.compile_calls[0]
        self.assertEqual("tenant-a", tenant_id)
        self.assertEqual((IntentId.BONUS_REQUEST,), draft.supported_intents)
        self.assertEqual((draft.read_bindings[0],), draft.read_bindings)
        self.assertEqual((), draft.read_bindings[0].depends_on)
        self.assertEqual(NOW, created_at)

    def test_tenant_and_executable_or_secret_fields_are_rejected_before_compile(self) -> None:
        cases = (
            ((), "tenant_id", "tenant-b"),
            ((), "code", "print('unsafe')"),
            ((), "endpoint", "https://example.invalid"),
            (("read_bindings", 0), "secret", "do-not-store"),
        )
        for path, field, value in cases:
            with self.subTest(field=field):
                payload = deepcopy(_payload())
                target: Any = payload
                for part in path:
                    target = target[part]
                target[field] = value

                response = self.client.post(
                    "/v1/admin/scenario-editor/compile",
                    json=payload,
                )

                self.assertEqual(422, response.status_code, response.text)
        self.assertEqual([], self.compiler.compile_calls)

    def test_semantic_rejection_is_a_typed_audited_compile_result(self) -> None:
        self.compiler.reject = True

        response = self.client.post(
            "/v1/admin/scenario-editor/compile",
            json=_payload(),
        )

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("rejected", body["status"])
        self.assertIsNone(body["scenario"])
        self.assertEqual("dependency_cycle", body["diagnostics"][0]["code"])
        self.assertEqual(
            ["read_bindings", "cycle-a"],
            body["diagnostics"][0]["path"],
        )
        self.assertEqual("tenant-a", body["audit_trace"]["tenant_id"])

    def test_uncomposed_editor_is_unavailable_for_both_routes(self) -> None:
        with TestClient(
            create_app(settings=_settings(), clock=lambda: NOW),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            responses = (
                client.get("/v1/admin/scenario-editor/catalog"),
                client.post("/v1/admin/scenario-editor/compile", json=_payload()),
            )

        for response in responses:
            with self.subTest(path=response.request.url.path):
                self.assertEqual(503, response.status_code, response.text)
                self.assertEqual("scenario_editor_unavailable", response.json()["code"])

    def test_internal_compiler_failure_is_safe(self) -> None:
        leak = "provider-detail-must-not-leak"
        self.compiler.error = RuntimeError(leak)

        response = self.client.post(
            "/v1/admin/scenario-editor/compile",
            json=_payload(),
        )

        self.assertEqual(500, response.status_code)
        self.assertEqual("scenario_editor_failed", response.json()["code"])
        self.assertNotIn(leak, response.text)

    def test_compile_openapi_has_no_tenant_or_executable_configuration_fields(self) -> None:
        schema = self.app.openapi()
        request_schema = schema["paths"]["/v1/admin/scenario-editor/compile"]["post"][
            "requestBody"
        ]["content"]["application/json"]["schema"]
        properties = _property_names(schema, request_schema)

        for forbidden in ("tenant", "code", "endpoint", "secret"):
            with self.subTest(forbidden=forbidden):
                self.assertFalse(
                    any(forbidden in name.casefold() for name in properties),
                    properties,
                )

    def test_runtime_facade_builds_an_exact_catalog_for_each_tenant(self) -> None:
        facade = _TenantScenarioEditorCompiler(
            model_name="configured-model",
            max_output_tokens=1_024,
        )
        with TestClient(
            create_app(
                settings=_settings(),
                admin_scenario_editor_service=facade,
                clock=lambda: NOW,
            ),
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client:
            catalogs: list[dict[str, Any]] = []
            for tenant_id in ("tenant-a", "tenant-b"):
                headers = {"X-MAS-Tenant-ID": tenant_id}
                catalog_response = client.get(
                    "/v1/admin/scenario-editor/catalog",
                    headers=headers,
                )
                compile_response = client.post(
                    "/v1/admin/scenario-editor/compile",
                    headers=headers,
                    json=_payload(),
                )

                self.assertEqual(200, catalog_response.status_code, catalog_response.text)
                self.assertEqual(tenant_id, catalog_response.json()["tenant_id"])
                self.assertEqual(200, compile_response.status_code, compile_response.text)
                self.assertEqual("compiled", compile_response.json()["status"])
                self.assertEqual(
                    tenant_id,
                    compile_response.json()["audit_trace"]["tenant_id"],
                )
                self.assertEqual(
                    tenant_id,
                    compile_response.json()["scenario"]["tenant_id"],
                )
                self.assertEqual(
                    model_profile_ref("configured-model", 1_024).model_dump(mode="json"),
                    compile_response.json()["scenario"]["dependency_lock"][
                        "model_profile"
                    ],
                )
                catalogs.append(catalog_response.json())

        self.assertNotEqual(catalogs[0]["tenant_id"], catalogs[1]["tenant_id"])

    def test_editor_routes_do_not_depend_on_promotions_composition(self) -> None:
        application = FastAPI()
        application.include_router(
            create_admin_router(
                auth_dependency=lambda: AuthenticatedAdminContext(tenant_id="tenant-a"),
                service_dependency=lambda: object(),
                clock_dependency=lambda: (lambda: NOW),
                promotion_service_dependency=None,
                scenario_editor_service_dependency=lambda: self.compiler,
            )
        )

        with TestClient(application) as client:
            response = client.get("/v1/admin/scenario-editor/catalog")

        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual("tenant-a", response.json()["tenant_id"])


def _property_names(document: dict[str, Any], node: dict[str, Any]) -> set[str]:
    reference = node.get("$ref")
    if isinstance(reference, str):
        prefix = "#/components/schemas/"
        if not reference.startswith(prefix):
            raise AssertionError(f"unexpected OpenAPI reference: {reference}")
        node = document["components"]["schemas"][reference.removeprefix(prefix)]

    names = set(node.get("properties", {}))
    children = list(node.get("properties", {}).values())
    if isinstance(node.get("items"), dict):
        children.append(node["items"])
    for union_key in ("allOf", "anyOf", "oneOf"):
        children.extend(node.get(union_key, ()))
    for child in children:
        if isinstance(child, dict):
            names.update(_property_names(document, child))
    return names


if __name__ == "__main__":
    unittest.main()
