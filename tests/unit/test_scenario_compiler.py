from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime, timedelta, timezone

from intent_platform.application.default_read_only_scenario import (
    HISTORY_TOOL_REF,
    default_read_bindings,
    default_read_capabilities,
    default_tool_definitions,
)
from intent_platform.application.scenario_compiler import (
    DEFAULT_SCENARIO_COMPILER_REF,
    ScenarioCompiler,
    ScenarioCompilerBaseProfile,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.context import ActionBindingLock, DependencyLock
from intent_platform.domain.enums import ActionName, IntentId
from intent_platform.domain.scenario_authoring import (
    ScenarioCompilation,
    ScenarioCompilationDiagnosticCode,
    ScenarioCompilationStatus,
    ScenarioCompilerCatalog,
    ScenarioDraft,
    ScenarioDraftReadBinding,
    ScenarioReadCapability,
)
from intent_platform.domain.scenarios import (
    ReadToolDefinition,
    ReadToolGrant,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)
from pydantic import ValidationError

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)


def ref(kind: str, definition_id: str, version: str = "1.0.0") -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version=version,
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:{version}"),
    )


BASE_SCENARIO = ref("scenario", "server-owned-base")
PROMPT = ref("prompt", "understanding-prompt")
MODEL = ref("model", "structured-model")
PROFILE_TOOL = ref("tool", "account-profile")
PAYOUT_TOOL = ref("tool", "latest-payout")
UNKNOWN_TOOL = ref("tool", "unknown-tool")
PROFILE_INPUT = ref("tool-input-schema", "account-profile-input")
PROFILE_OUTPUT = ref("tool-output-schema", "account-profile-output")
PAYOUT_INPUT = ref("tool-input-schema", "latest-payout-input")
PAYOUT_OUTPUT = ref("tool-output-schema", "latest-payout-output")


def tool_definition(
    tool_ref: VersionedRef,
    *,
    grants: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("tenant-a", ("subject_profile", "subject_profile_extended")),
    ),
    input_kinds: tuple[str, ...] = (),
) -> ReadToolDefinition:
    input_schema = PROFILE_INPUT if tool_ref == PROFILE_TOOL else PAYOUT_INPUT
    output_schema = PROFILE_OUTPUT if tool_ref == PROFILE_TOOL else PAYOUT_OUTPUT
    return ReadToolDefinition(
        tool_ref=tool_ref,
        input_schema_ref=input_schema,
        output_schema_ref=output_schema,
        input_artifact_kinds=input_kinds,
        grants=tuple(
            ReadToolGrant(tenant_id=tenant_id, purposes=purposes)
            for tenant_id, purposes in grants
        ),
    )


def compiler(
    *,
    profile_tools: tuple[VersionedRef, ...] = (PROFILE_TOOL, PAYOUT_TOOL),
    definitions: tuple[ReadToolDefinition, ...] | None = None,
    capabilities: tuple[ScenarioReadCapability, ...] | None = None,
) -> ScenarioCompiler:
    if definitions is None:
        definitions = (
            tool_definition(PROFILE_TOOL),
            tool_definition(
                PAYOUT_TOOL,
                grants=(("tenant-a", ("latest_payout",)),),
            ),
        )
    if capabilities is None:
        capabilities = tuple(
            capability
            for intent in IntentId
            for capability in (
                ScenarioReadCapability(
                    intent_id=intent,
                    tool_ref=PROFILE_TOOL,
                    purpose="subject_profile",
                ),
                ScenarioReadCapability(
                    intent_id=intent,
                    tool_ref=PAYOUT_TOOL,
                    purpose="latest_payout",
                ),
            )
            if capability.tool_ref in profile_tools
        )
    return ScenarioCompiler(
        compiler_ref=DEFAULT_SCENARIO_COMPILER_REF,
        base_profiles=(
            ScenarioCompilerBaseProfile(
                profile_id="support-profile",
                dependency_lock=DependencyLock(
                    scenario=BASE_SCENARIO,
                    prompt_bundle=PROMPT,
                    model_profile=MODEL,
                    tools=profile_tools,
                ),
                allowed_intents=tuple(IntentId),
                read_capabilities=capabilities,
            ),
        ),
        tool_definitions=definitions,
    )


def binding(
    binding_id: str,
    intent_id: IntentId,
    *,
    tool_ref: VersionedRef = PROFILE_TOOL,
    purpose: str = "subject_profile",
    input_schema_ref: VersionedRef | None = None,
    output_schema_ref: VersionedRef | None = None,
    input_kinds: tuple[str, ...] = (),
    depends_on: tuple[str, ...] = (),
    timeout_ms: int = 5_000,
) -> ScenarioDraftReadBinding:
    if input_schema_ref is None:
        input_schema_ref = PROFILE_INPUT if tool_ref == PROFILE_TOOL else PAYOUT_INPUT
    if output_schema_ref is None:
        output_schema_ref = PROFILE_OUTPUT if tool_ref == PROFILE_TOOL else PAYOUT_OUTPUT
    return ScenarioDraftReadBinding(
        binding_id=binding_id,
        intent_id=intent_id,
        tool_ref=tool_ref,
        purpose=purpose,
        input_schema_ref=input_schema_ref,
        output_schema_ref=output_schema_ref,
        argument_artifact_kinds=input_kinds,
        depends_on=depends_on,
        timeout_ms=timeout_ms,
    )


def draft(
    *bindings: ScenarioDraftReadBinding,
    supported_intents: tuple[IntentId, ...] = (IntentId.BONUS_REQUEST,),
    base_profile_id: str = "support-profile",
) -> ScenarioDraft:
    return ScenarioDraft(
        definition_id="tenant-support-scenario",
        version="1.0.0",
        base_profile_id=base_profile_id,
        supported_intents=supported_intents,
        read_bindings=bindings,
    )


def diagnostic_codes(
    outcome: ScenarioCompilation,
) -> set[ScenarioCompilationDiagnosticCode]:
    return {diagnostic.code for diagnostic in outcome.diagnostics}


class ScenarioCompilerTests(unittest.TestCase):
    def test_compiles_deterministically_to_an_inactive_draft_with_audit(self) -> None:
        service = compiler()
        source = draft(
            binding("profile-read", IntentId.BONUS_REQUEST),
            binding(
                "payout-read",
                IntentId.PAYOUT_STATUS,
                tool_ref=PAYOUT_TOOL,
                purpose="latest_payout",
            ),
            supported_intents=(IntentId.BONUS_REQUEST, IntentId.PAYOUT_STATUS),
        )

        first = service.compile(tenant_id="tenant-a", draft=source, created_at=NOW)
        second = service.compile(
            tenant_id="tenant-a",
            draft=source,
            created_at=NOW + timedelta(seconds=1),
        )

        self.assertEqual(ScenarioCompilationStatus.COMPILED, first.status)
        self.assertEqual((), first.diagnostics)
        self.assertIsNotNone(first.scenario)
        self.assertIsNotNone(second.scenario)
        assert first.scenario is not None
        assert second.scenario is not None
        self.assertEqual(first.scenario.scenario_ref, second.scenario.scenario_ref)
        self.assertEqual(
            first.scenario.scenario_ref,
            first.scenario.dependency_lock.scenario,
        )
        self.assertEqual("tenant-a", first.scenario.tenant_id)
        self.assertEqual(ScenarioLifecycleStatus.INACTIVE, first.scenario.lifecycle_status)
        self.assertEqual(
            ScenarioPublicationStatus.DRAFT,
            first.scenario.publication_status,
        )
        self.assertEqual(source.canonical_fingerprint(), first.audit_trace.draft_fingerprint)
        self.assertNotEqual(
            first.audit_trace.compilation_id,
            second.audit_trace.compilation_id,
        )

    def test_audit_normalizes_equivalent_instants_and_rejects_naive_time(self) -> None:
        service = compiler(profile_tools=(PROFILE_TOOL,))
        source = draft(binding("profile-read", IntentId.BONUS_REQUEST))
        offset_instant = NOW.astimezone(timezone(timedelta(hours=2)))

        utc_result = service.compile(
            tenant_id="tenant-a",
            draft=source,
            created_at=NOW,
        )
        offset_result = service.compile(
            tenant_id="tenant-a",
            draft=source,
            created_at=offset_instant,
        )

        self.assertEqual(
            utc_result.audit_trace.compilation_id,
            offset_result.audit_trace.compilation_id,
        )
        self.assertEqual(NOW, offset_result.audit_trace.created_at)
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            service.compile(
                tenant_id="tenant-a",
                draft=source,
                created_at=NOW.replace(tzinfo=None),
            )

    def test_semantic_mutation_changes_the_scenario_reference(self) -> None:
        service = compiler()
        original = draft(binding("profile-read", IntentId.BONUS_REQUEST))
        changed_binding = original.read_bindings[0].model_copy(
            update={"timeout_ms": 6_000}
        )
        changed = original.model_copy(update={"read_bindings": (changed_binding,)})

        baseline = service.compile(tenant_id="tenant-a", draft=original, created_at=NOW)
        mutation = service.compile(tenant_id="tenant-a", draft=changed, created_at=NOW)

        self.assertIsNotNone(baseline.scenario)
        self.assertIsNotNone(mutation.scenario)
        assert baseline.scenario is not None
        assert mutation.scenario is not None
        self.assertNotEqual(
            baseline.scenario.scenario_ref,
            mutation.scenario.scenario_ref,
        )

    def test_fingerprint_uses_the_actual_pruned_dependency_lock(self) -> None:
        source = draft(binding("profile-read", IntentId.BONUS_REQUEST))
        profile_capabilities = tuple(
            ScenarioReadCapability(
                intent_id=intent,
                tool_ref=PROFILE_TOOL,
                purpose="subject_profile",
            )
            for intent in IntentId
        )
        narrow = compiler(
            profile_tools=(PROFILE_TOOL,),
            capabilities=profile_capabilities,
        ).compile(tenant_id="tenant-a", draft=source, created_at=NOW)
        wide = compiler(
            profile_tools=(PROFILE_TOOL, PAYOUT_TOOL),
            capabilities=profile_capabilities,
        ).compile(tenant_id="tenant-a", draft=source, created_at=NOW)

        self.assertIsNotNone(narrow.scenario)
        self.assertIsNotNone(wide.scenario)
        assert narrow.scenario is not None
        assert wide.scenario is not None
        self.assertEqual((PROFILE_TOOL,), narrow.scenario.dependency_lock.tools)
        self.assertEqual(
            narrow.scenario.dependency_lock.tools,
            wide.scenario.dependency_lock.tools,
        )
        self.assertEqual(narrow.scenario.scenario_ref, wide.scenario.scenario_ref)

    def test_compilation_contract_rejects_forged_active_or_published_outcomes(
        self,
    ) -> None:
        compiled = compiler().compile(
            tenant_id="tenant-a",
            draft=draft(binding("profile-read", IntentId.BONUS_REQUEST)),
            created_at=NOW,
        )
        self.assertIsNotNone(compiled.scenario)
        assert compiled.scenario is not None
        forged_states = (
            {"lifecycle_status": ScenarioLifecycleStatus.ACTIVE},
            {"publication_status": ScenarioPublicationStatus.PUBLISHED},
        )
        for forged_state in forged_states:
            with self.subTest(forged_state=forged_state), self.assertRaisesRegex(
                ValidationError,
                "inactive draft",
            ):
                ScenarioCompilation(
                    status=ScenarioCompilationStatus.COMPILED,
                    audit_trace=compiled.audit_trace,
                    scenario=compiled.scenario.model_copy(update=forged_state),
                )

    def test_draft_contract_forbids_authority_and_arbitrary_configuration_fields(self) -> None:
        source = draft(binding("profile-read", IntentId.BONUS_REQUEST))
        payload = source.model_dump(mode="python")
        forbidden_fields = (
            "tenant_id",
            "code",
            "endpoint",
            "secret",
            "persistence",
            "lifecycle_status",
            "publication_status",
        )
        for field_name in forbidden_fields:
            with self.subTest(field_name=field_name), self.assertRaises(ValidationError):
                ScenarioDraft.model_validate({**payload, field_name: "forged"})

        with self.assertRaises(ValidationError):
            source.read_bindings[0].timeout_ms = 1  # type: ignore[misc]

    def test_rejects_exact_reference_schema_shape_and_profile_tampering(self) -> None:
        service = compiler(profile_tools=(PROFILE_TOOL,))
        forged_tool_ref = PROFILE_TOOL.model_copy(
            update={"fingerprint": fingerprint_text("forged-tool")}
        )
        cases = (
            (
                draft(
                    binding(
                        "profile-read",
                        IntentId.BONUS_REQUEST,
                        tool_ref=forged_tool_ref,
                        input_schema_ref=PROFILE_INPUT,
                        output_schema_ref=PROFILE_OUTPUT,
                    )
                ),
                ScenarioCompilationDiagnosticCode.TOOL_REFERENCE_MISMATCH,
            ),
            (
                draft(
                    binding(
                        "profile-read",
                        IntentId.BONUS_REQUEST,
                        input_schema_ref=ref(
                            "tool-input-schema",
                            "forged-profile-input",
                        ),
                    )
                ),
                ScenarioCompilationDiagnosticCode.SCHEMA_MISMATCH,
            ),
            (
                draft(
                    binding(
                        "profile-read",
                        IntentId.BONUS_REQUEST,
                        input_kinds=("subject_lookup",),
                    )
                ),
                ScenarioCompilationDiagnosticCode.ARGUMENT_SHAPE_MISMATCH,
            ),
            (
                draft(
                    binding(
                        "payout-read",
                        IntentId.BONUS_REQUEST,
                        tool_ref=PAYOUT_TOOL,
                        purpose="latest_payout",
                    )
                ),
                ScenarioCompilationDiagnosticCode.TOOL_OUTSIDE_BASE_PROFILE,
            ),
            (
                draft(
                    binding(
                        "unknown-read",
                        IntentId.BONUS_REQUEST,
                        tool_ref=UNKNOWN_TOOL,
                    )
                ),
                ScenarioCompilationDiagnosticCode.TOOL_NOT_ALLOWLISTED,
            ),
        )
        for source, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                outcome = service.compile(
                    tenant_id="tenant-a",
                    draft=source,
                    created_at=NOW,
                )
                self.assertEqual(ScenarioCompilationStatus.REJECTED, outcome.status)
                self.assertIn(expected_code, diagnostic_codes(outcome))
                self.assertIsNone(outcome.scenario)

    def test_schema_diagnostics_point_to_the_exact_input_and_output_fields(self) -> None:
        outcome = compiler(profile_tools=(PROFILE_TOOL,)).compile(
            tenant_id="tenant-a",
            draft=draft(
                binding(
                    "profile-read",
                    IntentId.BONUS_REQUEST,
                    input_schema_ref=ref("tool-input-schema", "forged-input"),
                    output_schema_ref=ref("tool-output-schema", "forged-output"),
                )
            ),
            created_at=NOW,
        )

        schema_paths = {
            diagnostic.path
            for diagnostic in outcome.diagnostics
            if diagnostic.code == ScenarioCompilationDiagnosticCode.SCHEMA_MISMATCH
        }
        self.assertEqual(
            {
                ("read_bindings", "0", "input_schema_ref"),
                ("read_bindings", "0", "output_schema_ref"),
            },
            schema_paths,
        )

    def test_rejects_cross_intent_tool_purpose_reuse_not_in_profile_mapping(self) -> None:
        service = compiler(
            capabilities=(
                ScenarioReadCapability(
                    intent_id=IntentId.BONUS_REQUEST,
                    tool_ref=PROFILE_TOOL,
                    purpose="subject_profile",
                ),
                ScenarioReadCapability(
                    intent_id=IntentId.PAYOUT_STATUS,
                    tool_ref=PAYOUT_TOOL,
                    purpose="latest_payout",
                ),
            )
        )
        outcome = service.compile(
            tenant_id="tenant-a",
            draft=draft(
                binding(
                    "forged-payout-read",
                    IntentId.BONUS_REQUEST,
                    tool_ref=PAYOUT_TOOL,
                    purpose="latest_payout",
                )
            ),
            created_at=NOW,
        )

        self.assertEqual(ScenarioCompilationStatus.REJECTED, outcome.status)
        self.assertIn(
            ScenarioCompilationDiagnosticCode.READ_CAPABILITY_NOT_ALLOWED,
            diagnostic_codes(outcome),
        )

    def test_filters_the_catalog_and_rejects_missing_tenant_grants(self) -> None:
        service = compiler(
            definitions=(
                tool_definition(
                    PROFILE_TOOL,
                    grants=(("tenant-a", ("subject_profile",)),),
                ),
                tool_definition(
                    PAYOUT_TOOL,
                    grants=(("tenant-b", ("latest_payout",)),),
                ),
            )
        )

        tenant_a_catalog = service.catalog_for("tenant-a")
        tenant_b_catalog = service.catalog_for("tenant-b")
        self.assertEqual(
            {PROFILE_TOOL},
            {
                capability.tool_ref
                for capability in tenant_a_catalog.base_profiles[0].read_capabilities
            },
        )
        self.assertEqual(
            {PAYOUT_TOOL},
            {
                capability.tool_ref
                for capability in tenant_b_catalog.base_profiles[0].read_capabilities
            },
        )
        self.assertEqual(("subject_profile",), tenant_a_catalog.tools[0].purposes)
        serialized = json.dumps(tenant_a_catalog.model_dump(mode="json"), sort_keys=True)
        for forbidden_name in ("handler", "endpoint", "secret", "grants"):
            self.assertNotIn(forbidden_name, serialized)

        outcome = service.compile(
            tenant_id="tenant-b",
            draft=draft(binding("profile-read", IntentId.BONUS_REQUEST)),
            created_at=NOW,
        )
        self.assertEqual(ScenarioCompilationStatus.REJECTED, outcome.status)
        self.assertIn(
            ScenarioCompilationDiagnosticCode.TENANT_GRANT_DENIED,
            diagnostic_codes(outcome),
        )

        compiled = service.compile(
            tenant_id="tenant-a",
            draft=draft(binding("profile-read", IntentId.BONUS_REQUEST)),
            created_at=NOW,
        )
        self.assertIsNotNone(compiled.scenario)
        assert compiled.scenario is not None
        self.assertEqual((PROFILE_TOOL,), compiled.scenario.dependency_lock.tools)

    def test_catalog_contract_rejects_a_tool_purpose_without_a_capability(self) -> None:
        catalog = compiler(profile_tools=(PROFILE_TOOL,)).catalog_for("tenant-a")
        tool = catalog.tools[0]

        with self.assertRaisesRegex(ValidationError, "orphan tool purpose"):
            ScenarioCompilerCatalog(
                tenant_id=catalog.tenant_id,
                compiler_ref=catalog.compiler_ref,
                base_profiles=catalog.base_profiles,
                tools=(
                    tool.model_copy(
                        update={"purposes": (*tool.purposes, "orphan-purpose")}
                    ),
                ),
                ceilings=catalog.ceilings,
            )

    def test_base_profiles_cannot_carry_execution_authority(self) -> None:
        base_lock = DependencyLock(
            scenario=BASE_SCENARIO,
            prompt_bundle=PROMPT,
            model_profile=MODEL,
            tools=(PROFILE_TOOL,),
        )
        action_ref = ref("action", "write-account")
        forged_authority = (
            {"authenticators": (ref("authenticator", "operator-auth"),)},
            {"approval_roles": ("owner",)},
            {"actions": (action_ref,)},
            {
                "actions": (action_ref,),
                "action_bindings": (
                    ActionBindingLock(
                        action=ActionName.REQUEST_BONUS,
                        action_ref=action_ref,
                        binding_ref=ref("action-binding", "write-account-binding"),
                        executor_ref=ref("executor", "write-account-executor"),
                    ),
                ),
            },
        )
        for update in forged_authority:
            with self.subTest(update=update), self.assertRaisesRegex(
                ValidationError,
                "authority-free",
            ):
                ScenarioCompilerBaseProfile(
                    profile_id="support-profile",
                    dependency_lock=base_lock.model_copy(update=update),
                    allowed_intents=(IntentId.BONUS_REQUEST,),
                    read_capabilities=(
                        ScenarioReadCapability(
                            intent_id=IntentId.BONUS_REQUEST,
                            tool_ref=PROFILE_TOOL,
                            purpose="subject_profile",
                        ),
                    ),
                )

    def test_rejects_cycle_depth_and_cross_intent_dependencies_with_typed_codes(
        self,
    ) -> None:
        service = compiler(profile_tools=(PROFILE_TOOL,))
        cases = (
            (
                draft(
                    binding("first-read", IntentId.BONUS_REQUEST, depends_on=("second-read",)),
                    binding("second-read", IntentId.BONUS_REQUEST, depends_on=("first-read",)),
                ),
                ScenarioCompilationDiagnosticCode.DEPENDENCY_CYCLE,
            ),
            (
                draft(
                    binding("first-read", IntentId.BONUS_REQUEST),
                    binding("second-read", IntentId.BONUS_REQUEST, depends_on=("first-read",)),
                    binding("third-read", IntentId.BONUS_REQUEST, depends_on=("second-read",)),
                ),
                ScenarioCompilationDiagnosticCode.DEPENDENCY_DEPTH_EXCEEDED,
            ),
            (
                draft(
                    binding("bonus-read", IntentId.BONUS_REQUEST),
                    binding(
                        "payout-read",
                        IntentId.PAYOUT_STATUS,
                        depends_on=("bonus-read",),
                    ),
                    supported_intents=(IntentId.BONUS_REQUEST, IntentId.PAYOUT_STATUS),
                ),
                ScenarioCompilationDiagnosticCode.CROSS_INTENT_DEPENDENCY,
            ),
        )
        for source, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                outcome = service.compile(
                    tenant_id="tenant-a",
                    draft=source,
                    created_at=NOW,
                )
                self.assertEqual(ScenarioCompilationStatus.REJECTED, outcome.status)
                self.assertIn(expected_code, diagnostic_codes(outcome))

    def test_allows_a_broad_catalog_when_every_top_three_intents_stay_bounded(self) -> None:
        service = compiler(profile_tools=(PROFILE_TOOL,))
        broad_intents = (
            IntentId.BONUS_ELIGIBILITY,
            IntentId.BONUS_REQUEST,
            IntentId.PROMOTIONS,
            IntentId.PAYOUT_STATUS,
            IntentId.DOCUMENT_STATUS,
            IntentId.TECHNICAL_ISSUE,
            IntentId.HUMAN_OPERATOR,
        )
        source = draft(
            *(
                binding(f"read-{intent.value}", intent)
                for intent in broad_intents
            ),
            supported_intents=broad_intents,
        )

        outcome = service.compile(
            tenant_id="tenant-a",
            draft=source,
            created_at=NOW,
        )

        self.assertEqual(ScenarioCompilationStatus.COMPILED, outcome.status)
        self.assertIsNotNone(outcome.scenario)
        assert outcome.scenario is not None
        self.assertGreater(len(outcome.scenario.read_bindings), 4)

    def test_rejects_a_top_three_intent_combination_above_the_read_ceiling(self) -> None:
        service = compiler(profile_tools=(PROFILE_TOOL,))
        source = draft(
            binding("bonus-one", IntentId.BONUS_REQUEST),
            binding("bonus-two", IntentId.BONUS_REQUEST),
            binding("payout-one", IntentId.PAYOUT_STATUS),
            binding("payout-two", IntentId.PAYOUT_STATUS),
            binding("document-one", IntentId.DOCUMENT_STATUS),
            supported_intents=(
                IntentId.BONUS_REQUEST,
                IntentId.PAYOUT_STATUS,
                IntentId.DOCUMENT_STATUS,
            ),
        )

        outcome = service.compile(
            tenant_id="tenant-a",
            draft=source,
            created_at=NOW,
        )

        self.assertEqual(ScenarioCompilationStatus.REJECTED, outcome.status)
        self.assertIn(
            ScenarioCompilationDiagnosticCode.READ_CALL_LIMIT_EXCEEDED,
            diagnostic_codes(outcome),
        )
        self.assertIn(
            ScenarioCompilationDiagnosticCode.PARALLEL_READ_LIMIT_EXCEEDED,
            diagnostic_codes(outcome),
        )

    def test_unknown_profile_is_a_bounded_semantic_rejection(self) -> None:
        outcome = compiler().compile(
            tenant_id="tenant-a",
            draft=draft(base_profile_id="missing-profile"),
            created_at=NOW,
        )

        self.assertEqual(ScenarioCompilationStatus.REJECTED, outcome.status)
        self.assertEqual(
            {ScenarioCompilationDiagnosticCode.UNKNOWN_BASE_PROFILE},
            diagnostic_codes(outcome),
        )
        self.assertLessEqual(len(outcome.diagnostics), 32)

    def test_default_capability_mapping_drives_bindings_history_and_grants(self) -> None:
        capabilities = default_read_capabilities()
        capability_keys = {
            (capability.intent_id, capability.tool_ref, capability.purpose)
            for capability in capabilities
        }
        binding_keys = {
            (binding.intent_id, binding.tool_ref, binding.purpose)
            for binding in default_read_bindings()
        }
        self.assertLessEqual(binding_keys, capability_keys)
        self.assertEqual(
            set(IntentId) - {IntentId.GREETING, IntentId.UNKNOWN},
            {
                capability.intent_id
                for capability in capabilities
                if capability.tool_ref == HISTORY_TOOL_REF
            },
        )

        definitions = {
            definition.tool_ref: definition
            for definition in default_tool_definitions("tenant-a")
        }
        for capability in capabilities:
            with self.subTest(capability=capability):
                self.assertTrue(
                    definitions[capability.tool_ref].grants_access(
                        tenant_id="tenant-a",
                        purpose=capability.purpose,
                    )
                )


if __name__ == "__main__":
    unittest.main()
