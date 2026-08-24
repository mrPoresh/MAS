from __future__ import annotations

import json
from datetime import UTC, datetime
from itertools import combinations
from typing import Annotated

from pydantic import Field, ValidationError, model_validator

from intent_platform.application.default_read_only_scenario import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MODEL_NAME,
    default_dependency_lock,
    default_read_capabilities,
    default_tool_definitions,
)
from intent_platform.domain.base import ContractModel, VersionedRef, fingerprint_text
from intent_platform.domain.context import DependencyLock
from intent_platform.domain.enums import IntentId
from intent_platform.domain.limits import ExecutionLimits
from intent_platform.domain.scenario_authoring import (
    ScenarioAuthoringId,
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
    ScenarioDraftReadBinding,
    ScenarioReadCapability,
)
from intent_platform.domain.scenarios import (
    ReadToolDefinition,
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
    ScenarioReadBinding,
)

DEFAULT_SCENARIO_COMPILER_REF = VersionedRef(
    kind="scenario-compiler",
    definition_id="structured-scenario-compiler",
    version="1.1.0",
    fingerprint=fingerprint_text("structured-scenario-compiler:v2"),
)
DEFAULT_READ_ONLY_BASE_PROFILE_ID = "default-read-only"
_MAX_DIAGNOSTICS = 32
_DEFAULT_LIMITS = ExecutionLimits()


class ScenarioCompilerBaseProfile(ContractModel):
    """Server-owned, authority-free dependency material available to the compiler."""

    profile_id: ScenarioAuthoringId
    dependency_lock: DependencyLock
    allowed_intents: Annotated[
        tuple[IntentId, ...],
        Field(min_length=1, max_length=len(IntentId)),
    ]
    read_capabilities: Annotated[
        tuple[ScenarioReadCapability, ...],
        Field(max_length=64),
    ] = ()

    @model_validator(mode="after")
    def validate_profile(self) -> ScenarioCompilerBaseProfile:
        if len(self.allowed_intents) != len(set(self.allowed_intents)):
            raise ValueError("scenario compiler base profile cannot repeat an intent")
        if len(self.dependency_lock.tools) > 32:
            raise ValueError("scenario compiler base profile contains too many tools")
        if (
            self.dependency_lock.authenticators
            or self.dependency_lock.approval_roles
            or self.dependency_lock.actions
            or self.dependency_lock.action_bindings
        ):
            raise ValueError("scenario compiler base profile must be authority-free")
        capability_keys = [
            (capability.intent_id, capability.tool_ref, capability.purpose)
            for capability in self.read_capabilities
        ]
        if len(capability_keys) != len(set(capability_keys)):
            raise ValueError("scenario compiler base profile cannot repeat a read capability")
        if any(
            capability.intent_id not in self.allowed_intents
            for capability in self.read_capabilities
        ):
            raise ValueError("scenario compiler capability uses an unsupported intent")
        if any(
            capability.tool_ref not in self.dependency_lock.tools
            for capability in self.read_capabilities
        ):
            raise ValueError("scenario compiler capability uses a tool outside the base lock")
        return self


class ScenarioCompiler:
    """Compile an untrusted structured draft against server-owned exact pins."""

    def __init__(
        self,
        *,
        compiler_ref: VersionedRef,
        base_profiles: tuple[ScenarioCompilerBaseProfile, ...],
        tool_definitions: tuple[ReadToolDefinition, ...],
        limits: ExecutionLimits = _DEFAULT_LIMITS,
    ) -> None:
        if compiler_ref.kind != "scenario-compiler":
            raise ValueError("scenario compiler must have kind scenario-compiler")
        if not base_profiles:
            raise ValueError("scenario compiler requires a server-owned base profile")
        profile_ids = [profile.profile_id for profile in base_profiles]
        if len(profile_ids) != len(set(profile_ids)):
            raise ValueError("scenario compiler cannot repeat a base profile")

        definitions_by_ref: dict[str, ReadToolDefinition] = {}
        definitions_by_identity: dict[tuple[str, str, str], ReadToolDefinition] = {}
        for definition in tool_definitions:
            ref_key = definition.tool_ref.canonical_fingerprint()
            identity_key = _ref_identity(definition.tool_ref)
            if ref_key in definitions_by_ref or identity_key in definitions_by_identity:
                raise ValueError("scenario compiler cannot repeat a tool definition")
            definitions_by_ref[ref_key] = definition
            definitions_by_identity[identity_key] = definition

        self._compiler_ref = compiler_ref
        self._base_profiles = tuple(sorted(base_profiles, key=lambda profile: profile.profile_id))
        self._profiles_by_id = {profile.profile_id: profile for profile in base_profiles}
        self._tool_definitions = tuple(
            sorted(tool_definitions, key=lambda definition: _ref_identity(definition.tool_ref))
        )
        self._definitions_by_ref = definitions_by_ref
        self._definitions_by_identity = definitions_by_identity
        self._limits = limits

    def catalog_for(self, tenant_id: str) -> ScenarioCompilerCatalog:
        catalog_profiles: list[ScenarioCatalogBaseProfile] = []
        visible_purposes: dict[VersionedRef, set[str]] = {}
        for profile in self._base_profiles:
            capabilities = tuple(
                sorted(
                    (
                        capability
                        for capability in profile.read_capabilities
                        if self._capability_is_visible(capability, tenant_id)
                    ),
                    key=_capability_sort_key,
                )
            )
            catalog_profiles.append(
                ScenarioCatalogBaseProfile(
                    profile_id=profile.profile_id,
                    allowed_intents=tuple(
                        sorted(profile.allowed_intents, key=lambda intent: intent.value)
                    ),
                    read_capabilities=capabilities,
                )
            )
            for capability in capabilities:
                visible_purposes.setdefault(capability.tool_ref, set()).add(
                    capability.purpose
                )

        catalog_tools = tuple(
            ScenarioCatalogTool(
                tool_ref=definition.tool_ref,
                input_schema_ref=definition.input_schema_ref,
                output_schema_ref=definition.output_schema_ref,
                input_artifact_kinds=definition.input_artifact_kinds,
                purposes=tuple(sorted(visible_purposes[definition.tool_ref])),
            )
            for definition in self._tool_definitions
            if definition.tool_ref in visible_purposes
        )
        return ScenarioCompilerCatalog(
            tenant_id=tenant_id,
            compiler_ref=self._compiler_ref,
            base_profiles=tuple(catalog_profiles),
            tools=catalog_tools,
            ceilings=ScenarioCompilerCeilings(
                max_intents_per_run=self._limits.max_intents,
                max_read_calls_per_run=self._limits.max_read_tool_calls,
                max_parallel_reads_per_run=self._limits.max_parallel_read_tools,
            ),
        )

    def _capability_is_visible(
        self,
        capability: ScenarioReadCapability,
        tenant_id: str,
    ) -> bool:
        definition = self._definitions_by_ref.get(
            capability.tool_ref.canonical_fingerprint()
        )
        return definition is not None and definition.grants_access(
            tenant_id=tenant_id,
            purpose=capability.purpose,
        )

    def compile(
        self,
        *,
        tenant_id: str,
        draft: ScenarioDraft,
        created_at: datetime,
    ) -> ScenarioCompilation:
        catalog = self.catalog_for(tenant_id)
        audit_trace = _audit_trace(
            tenant_id=tenant_id,
            compiler_ref=self._compiler_ref,
            draft=draft,
            catalog=catalog,
            created_at=created_at,
        )
        diagnostics: list[ScenarioCompilationDiagnostic] = []
        profile = self._profiles_by_id.get(draft.base_profile_id)
        if profile is None:
            _add_diagnostic(
                diagnostics,
                ScenarioCompilationDiagnosticCode.UNKNOWN_BASE_PROFILE,
                ("base_profile_id",),
                "draft references an unknown server-owned base profile",
            )
            return _rejected(audit_trace, diagnostics)

        self._validate_intents(draft, profile, diagnostics)
        self._validate_bindings(tenant_id, draft, profile, diagnostics)
        self._validate_graph(draft, diagnostics)
        self._validate_limits(draft, diagnostics)
        if diagnostics:
            return _rejected(audit_trace, diagnostics)

        read_bindings = tuple(_compile_binding(binding) for binding in draft.read_bindings)
        selected_tool_refs = {binding.tool_ref for binding in read_bindings}
        pruned_lock = _with_selected_tools(
            profile.dependency_lock,
            tuple(
                tool_ref
                for tool_ref in profile.dependency_lock.tools
                if tool_ref in selected_tool_refs
            ),
        )
        scenario_ref = _scenario_ref(
            compiler_ref=self._compiler_ref,
            draft=draft,
            dependency_lock=pruned_lock,
            read_bindings=read_bindings,
        )
        dependency_lock = _pin_scenario(pruned_lock, scenario_ref)
        try:
            scenario = ScenarioDefinition(
                tenant_id=tenant_id,
                scenario_ref=scenario_ref,
                lifecycle_status=ScenarioLifecycleStatus.INACTIVE,
                publication_status=ScenarioPublicationStatus.DRAFT,
                supported_intents=draft.supported_intents,
                dependency_lock=dependency_lock,
                read_bindings=read_bindings,
            )
        except ValidationError:
            _add_diagnostic(
                diagnostics,
                ScenarioCompilationDiagnosticCode.INVALID_SCENARIO_DEFINITION,
                (),
                "compiled material failed the immutable scenario contract",
            )
            return _rejected(audit_trace, diagnostics)

        return ScenarioCompilation(
            status=ScenarioCompilationStatus.COMPILED,
            audit_trace=audit_trace,
            scenario=scenario,
        )

    def _validate_intents(
        self,
        draft: ScenarioDraft,
        profile: ScenarioCompilerBaseProfile,
        diagnostics: list[ScenarioCompilationDiagnostic],
    ) -> None:
        seen: set[IntentId] = set()
        allowed = set(profile.allowed_intents)
        for index, intent in enumerate(draft.supported_intents):
            path = ("supported_intents", str(index))
            if intent in seen:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.DUPLICATE_SUPPORTED_INTENT,
                    path,
                    "draft cannot repeat a supported intent",
                )
            seen.add(intent)
            if intent not in allowed:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.UNSUPPORTED_INTENT,
                    path,
                    "draft selects an intent outside the server-owned base profile",
                )

    def _validate_bindings(
        self,
        tenant_id: str,
        draft: ScenarioDraft,
        profile: ScenarioCompilerBaseProfile,
        diagnostics: list[ScenarioCompilationDiagnostic],
    ) -> None:
        supported_intents = set(draft.supported_intents)
        binding_ids: set[str] = set()
        profile_tools = set(profile.dependency_lock.tools)
        profile_capabilities = {
            (capability.intent_id, capability.tool_ref, capability.purpose)
            for capability in profile.read_capabilities
        }
        for index, binding in enumerate(draft.read_bindings):
            base_path = ("read_bindings", str(index))
            if binding.binding_id in binding_ids:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.DUPLICATE_BINDING_ID,
                    base_path + ("binding_id",),
                    "draft cannot repeat a read binding id",
                )
            binding_ids.add(binding.binding_id)
            if binding.intent_id not in supported_intents:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.BINDING_INTENT_NOT_SUPPORTED,
                    base_path + ("intent_id",),
                    "read binding uses an intent not selected by the draft",
                )

            definition = self._definitions_by_ref.get(
                binding.tool_ref.canonical_fingerprint()
            )
            if definition is None:
                same_identity = self._definitions_by_identity.get(
                    _ref_identity(binding.tool_ref)
                )
                if same_identity is None:
                    _add_diagnostic(
                        diagnostics,
                        ScenarioCompilationDiagnosticCode.TOOL_NOT_ALLOWLISTED,
                        base_path + ("tool_ref",),
                        "read binding does not reference an allowlisted tool",
                    )
                else:
                    _add_diagnostic(
                        diagnostics,
                        ScenarioCompilationDiagnosticCode.TOOL_REFERENCE_MISMATCH,
                        base_path + ("tool_ref",),
                        "read binding changes an exact allowlisted tool reference",
                    )
                continue

            if binding.tool_ref not in profile_tools:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.TOOL_OUTSIDE_BASE_PROFILE,
                    base_path + ("tool_ref",),
                    "read binding uses a tool outside the server-owned dependency lock",
                )
            elif (
                binding.intent_id,
                binding.tool_ref,
                binding.purpose,
            ) not in profile_capabilities:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.READ_CAPABILITY_NOT_ALLOWED,
                    base_path + ("purpose",),
                    "intent, tool and purpose combination is not allowed by the base profile",
                )
            if binding.input_schema_ref != definition.input_schema_ref:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.SCHEMA_MISMATCH,
                    base_path + ("input_schema_ref",),
                    "read binding input schema differs from the exact tool definition",
                )
            if binding.output_schema_ref != definition.output_schema_ref:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.SCHEMA_MISMATCH,
                    base_path + ("output_schema_ref",),
                    "read binding output schema differs from the exact tool definition",
                )
            if binding.argument_artifact_kinds != definition.input_artifact_kinds:
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.ARGUMENT_SHAPE_MISMATCH,
                    base_path + ("argument_artifact_kinds",),
                    "read binding input shape differs from the exact tool definition",
                )
            if not definition.grants_access(
                tenant_id=tenant_id,
                purpose=binding.purpose,
            ):
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.TENANT_GRANT_DENIED,
                    base_path + ("purpose",),
                    "tool purpose is not granted to the authenticated tenant",
                )

    def _validate_graph(
        self,
        draft: ScenarioDraft,
        diagnostics: list[ScenarioCompilationDiagnostic],
    ) -> None:
        ids = [binding.binding_id for binding in draft.read_bindings]
        has_duplicate_ids = len(ids) != len(set(ids))
        known_ids = set(ids)
        for index, binding in enumerate(draft.read_bindings):
            base_path = ("read_bindings", str(index), "depends_on")
            if len(binding.depends_on) != len(set(binding.depends_on)):
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.DUPLICATE_DEPENDENCY,
                    base_path,
                    "read binding cannot repeat a dependency",
                )
            if any(dependency not in known_ids for dependency in binding.depends_on):
                _add_diagnostic(
                    diagnostics,
                    ScenarioCompilationDiagnosticCode.UNKNOWN_DEPENDENCY,
                    base_path,
                    "read binding depends on an unknown binding",
                )

        if has_duplicate_ids:
            return
        bindings_by_id = {
            binding.binding_id: binding for binding in draft.read_bindings
        }
        if _has_cycle(bindings_by_id):
            _add_diagnostic(
                diagnostics,
                ScenarioCompilationDiagnosticCode.DEPENDENCY_CYCLE,
                ("read_bindings",),
                "scenario read graph must be acyclic",
            )
            return

        for index, binding in enumerate(draft.read_bindings):
            for dependency_id in binding.depends_on:
                dependency = bindings_by_id.get(dependency_id)
                if dependency is None:
                    continue
                path = ("read_bindings", str(index), "depends_on")
                if dependency.depends_on:
                    _add_diagnostic(
                        diagnostics,
                        ScenarioCompilationDiagnosticCode.DEPENDENCY_DEPTH_EXCEEDED,
                        path,
                        "scenario read dependency depth cannot exceed one",
                    )
                if dependency.intent_id != binding.intent_id:
                    _add_diagnostic(
                        diagnostics,
                        ScenarioCompilationDiagnosticCode.CROSS_INTENT_DEPENDENCY,
                        path,
                        "scenario reads cannot depend across intent owners",
                    )

    def _validate_limits(
        self,
        draft: ScenarioDraft,
        diagnostics: list[ScenarioCompilationDiagnostic],
    ) -> None:
        unique_intents = tuple(dict.fromkeys(draft.supported_intents))
        call_counts = {intent: 0 for intent in unique_intents}
        root_counts = {intent: 0 for intent in unique_intents}
        dependent_counts = {intent: 0 for intent in unique_intents}
        for binding in draft.read_bindings:
            if binding.intent_id not in call_counts:
                continue
            call_counts[binding.intent_id] += 1
            if binding.depends_on:
                dependent_counts[binding.intent_id] += 1
            else:
                root_counts[binding.intent_id] += 1

        worst_calls = 0
        worst_parallel = 0
        max_subset_size = min(self._limits.max_intents, len(unique_intents))
        for subset_size in range(1, max_subset_size + 1):
            for selected in combinations(unique_intents, subset_size):
                worst_calls = max(
                    worst_calls,
                    sum(call_counts[intent] for intent in selected),
                )
                worst_parallel = max(
                    worst_parallel,
                    sum(root_counts[intent] for intent in selected),
                    sum(dependent_counts[intent] for intent in selected),
                )

        if worst_calls > self._limits.max_read_tool_calls:
            _add_diagnostic(
                diagnostics,
                ScenarioCompilationDiagnosticCode.READ_CALL_LIMIT_EXCEEDED,
                ("read_bindings",),
                "a permitted intent combination exceeds the read-call ceiling",
            )
        if worst_parallel > self._limits.max_parallel_read_tools:
            _add_diagnostic(
                diagnostics,
                ScenarioCompilationDiagnosticCode.PARALLEL_READ_LIMIT_EXCEEDED,
                ("read_bindings",),
                "a permitted intent combination exceeds the parallel-read ceiling",
            )


def default_read_only_compiler_profile(
    *,
    model_name: str = DEFAULT_MODEL_NAME,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
) -> ScenarioCompilerBaseProfile:
    return ScenarioCompilerBaseProfile(
        profile_id=DEFAULT_READ_ONLY_BASE_PROFILE_ID,
        dependency_lock=default_dependency_lock(model_name, max_output_tokens),
        allowed_intents=tuple(IntentId),
        read_capabilities=default_read_capabilities(),
    )


def default_scenario_compiler(
    tenant_id: str,
    *,
    model_name: str = DEFAULT_MODEL_NAME,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
) -> ScenarioCompiler:
    """Build a tenant-bounded compiler from the current server-owned defaults."""

    return ScenarioCompiler(
        compiler_ref=DEFAULT_SCENARIO_COMPILER_REF,
        base_profiles=(
            default_read_only_compiler_profile(
                model_name=model_name,
                max_output_tokens=max_output_tokens,
            ),
        ),
        tool_definitions=default_tool_definitions(
            tenant_id,
            model_name,
            max_output_tokens,
        ),
    )


def _compile_binding(binding: ScenarioDraftReadBinding) -> ScenarioReadBinding:
    return ScenarioReadBinding(
        binding_id=binding.binding_id,
        intent_id=binding.intent_id,
        tool_ref=binding.tool_ref,
        purpose=binding.purpose,
        input_schema_ref=binding.input_schema_ref,
        output_schema_ref=binding.output_schema_ref,
        argument_artifact_kinds=binding.argument_artifact_kinds,
        depends_on=binding.depends_on,
        timeout_ms=binding.timeout_ms,
        output_limit_bytes=binding.output_limit_bytes,
    )


def _scenario_ref(
    *,
    compiler_ref: VersionedRef,
    draft: ScenarioDraft,
    dependency_lock: DependencyLock,
    read_bindings: tuple[ScenarioReadBinding, ...],
) -> VersionedRef:
    material = {
        "compiler_ref": compiler_ref.model_dump(mode="json"),
        "definition_id": draft.definition_id,
        "version": draft.version,
        "base_profile_id": draft.base_profile_id,
        "base_dependency_lock": dependency_lock.model_dump(
            mode="json",
            exclude={"scenario"},
        ),
        "supported_intents": [intent.value for intent in draft.supported_intents],
        "read_bindings": [
            binding.model_dump(mode="json") for binding in read_bindings
        ],
    }
    return VersionedRef(
        kind="scenario",
        definition_id=draft.definition_id,
        version=draft.version,
        fingerprint=fingerprint_text(_canonical_json(material)),
    )


def _pin_scenario(lock: DependencyLock, scenario_ref: VersionedRef) -> DependencyLock:
    return DependencyLock(
        scenario=scenario_ref,
        prompt_bundle=lock.prompt_bundle,
        model_profile=lock.model_profile,
        policies=lock.policies,
        tools=lock.tools,
        verifiers=lock.verifiers,
        authenticators=lock.authenticators,
        approval_roles=lock.approval_roles,
        actions=lock.actions,
        action_bindings=lock.action_bindings,
    )


def _with_selected_tools(
    lock: DependencyLock,
    selected_tools: tuple[VersionedRef, ...],
) -> DependencyLock:
    return DependencyLock(
        scenario=lock.scenario,
        prompt_bundle=lock.prompt_bundle,
        model_profile=lock.model_profile,
        policies=lock.policies,
        tools=selected_tools,
        verifiers=lock.verifiers,
    )


def _audit_trace(
    *,
    tenant_id: str,
    compiler_ref: VersionedRef,
    draft: ScenarioDraft,
    catalog: ScenarioCompilerCatalog,
    created_at: datetime,
) -> ScenarioCompilationAudit:
    normalized_created_at = _normalize_created_at(created_at)
    draft_fingerprint = draft.canonical_fingerprint()
    catalog_fingerprint = catalog.canonical_fingerprint()
    identity_material = {
        "tenant_id": tenant_id,
        "compiler_ref": compiler_ref.model_dump(mode="json"),
        "draft_fingerprint": draft_fingerprint,
        "catalog_fingerprint": catalog_fingerprint,
        "created_at": normalized_created_at.isoformat(),
    }
    compilation_fingerprint = fingerprint_text(_canonical_json(identity_material))
    return ScenarioCompilationAudit(
        compilation_id=f"scenario-compilation-{compilation_fingerprint[:32]}",
        tenant_id=tenant_id,
        compiler_ref=compiler_ref,
        base_profile_id=draft.base_profile_id,
        draft_fingerprint=draft_fingerprint,
        catalog_fingerprint=catalog_fingerprint,
        created_at=normalized_created_at,
    )


def _rejected(
    audit_trace: ScenarioCompilationAudit,
    diagnostics: list[ScenarioCompilationDiagnostic],
) -> ScenarioCompilation:
    return ScenarioCompilation(
        status=ScenarioCompilationStatus.REJECTED,
        audit_trace=audit_trace,
        diagnostics=tuple(diagnostics[:_MAX_DIAGNOSTICS]),
    )


def _add_diagnostic(
    diagnostics: list[ScenarioCompilationDiagnostic],
    code: ScenarioCompilationDiagnosticCode,
    path: tuple[str, ...],
    message: str,
) -> None:
    if len(diagnostics) >= _MAX_DIAGNOSTICS:
        return
    diagnostic = ScenarioCompilationDiagnostic(code=code, path=path, message=message)
    if any(
        existing.code == diagnostic.code and existing.path == diagnostic.path
        for existing in diagnostics
    ):
        return
    diagnostics.append(diagnostic)


def _has_cycle(bindings_by_id: dict[str, ScenarioDraftReadBinding]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(binding_id: str) -> bool:
        if binding_id in visiting:
            return True
        if binding_id in visited:
            return False
        visiting.add(binding_id)
        for dependency in bindings_by_id[binding_id].depends_on:
            if dependency in bindings_by_id and visit(dependency):
                return True
        visiting.remove(binding_id)
        visited.add(binding_id)
        return False

    return any(visit(binding_id) for binding_id in bindings_by_id)


def _capability_sort_key(
    capability: ScenarioReadCapability,
) -> tuple[str, tuple[str, str, str], str]:
    return (
        capability.intent_id.value,
        _ref_identity(capability.tool_ref),
        capability.purpose,
    )


def _normalize_created_at(created_at: datetime) -> datetime:
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("scenario compilation created_at must be timezone-aware")
    return created_at.astimezone(UTC)


def _ref_identity(ref: VersionedRef) -> tuple[str, str, str]:
    return (ref.kind, ref.definition_id, ref.version)


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
