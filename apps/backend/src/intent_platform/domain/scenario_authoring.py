from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    UtcDateTime,
    VersionedRef,
)
from .enums import IntentId
from .scenarios import (
    ArtifactKind,
    PurposeText,
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

ScenarioAuthoringId = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,79}$"),
]
ScenarioAuthoringVersion = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z0-9.-]+)?$", max_length=64),
]
DiagnosticPathPart = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z0-9_.-]{1,80}$"),
]
DiagnosticMessage = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=240),
]


class ScenarioDraftReadBinding(ContractModel):
    """A structured, authority-free read selection submitted to the compiler."""

    binding_id: ScenarioAuthoringId
    intent_id: IntentId
    tool_ref: VersionedRef
    purpose: PurposeText
    input_schema_ref: VersionedRef
    output_schema_ref: VersionedRef
    argument_artifact_kinds: Annotated[tuple[ArtifactKind, ...], Field(max_length=16)] = ()
    depends_on: Annotated[tuple[ScenarioAuthoringId, ...], Field(max_length=4)] = ()
    timeout_ms: Annotated[int, Field(ge=1, le=30_000)] = 5_000
    output_limit_bytes: Annotated[int, Field(ge=1, le=1_000_000)] = 64_000


class ScenarioDraft(ContractModel):
    """Untrusted structured authoring input; tenant and authority stay server-owned."""

    definition_id: ScenarioAuthoringId
    version: ScenarioAuthoringVersion
    base_profile_id: ScenarioAuthoringId
    supported_intents: Annotated[
        tuple[IntentId, ...],
        Field(min_length=1, max_length=len(IntentId)),
    ]
    read_bindings: Annotated[
        tuple[ScenarioDraftReadBinding, ...],
        Field(max_length=32),
    ] = ()


class ScenarioCompilationDiagnosticCode(StrEnum):
    UNKNOWN_BASE_PROFILE = "unknown_base_profile"
    DUPLICATE_SUPPORTED_INTENT = "duplicate_supported_intent"
    UNSUPPORTED_INTENT = "unsupported_intent"
    DUPLICATE_BINDING_ID = "duplicate_binding_id"
    BINDING_INTENT_NOT_SUPPORTED = "binding_intent_not_supported"
    TOOL_NOT_ALLOWLISTED = "tool_not_allowlisted"
    TOOL_REFERENCE_MISMATCH = "tool_reference_mismatch"
    TOOL_OUTSIDE_BASE_PROFILE = "tool_outside_base_profile"
    READ_CAPABILITY_NOT_ALLOWED = "read_capability_not_allowed"
    SCHEMA_MISMATCH = "schema_mismatch"
    ARGUMENT_SHAPE_MISMATCH = "argument_shape_mismatch"
    TENANT_GRANT_DENIED = "tenant_grant_denied"
    DUPLICATE_DEPENDENCY = "duplicate_dependency"
    UNKNOWN_DEPENDENCY = "unknown_dependency"
    DEPENDENCY_CYCLE = "dependency_cycle"
    DEPENDENCY_DEPTH_EXCEEDED = "dependency_depth_exceeded"
    CROSS_INTENT_DEPENDENCY = "cross_intent_dependency"
    READ_CALL_LIMIT_EXCEEDED = "read_call_limit_exceeded"
    PARALLEL_READ_LIMIT_EXCEEDED = "parallel_read_limit_exceeded"
    INVALID_SCENARIO_DEFINITION = "invalid_scenario_definition"


class ScenarioCompilationDiagnostic(ContractModel):
    code: ScenarioCompilationDiagnosticCode
    path: Annotated[tuple[DiagnosticPathPart, ...], Field(max_length=8)] = ()
    message: DiagnosticMessage


class ScenarioCompilerCeilings(ContractModel):
    max_intents_per_run: Annotated[int, Field(ge=1, le=3)]
    max_read_calls_per_run: Annotated[int, Field(ge=1, le=4)]
    max_parallel_reads_per_run: Annotated[int, Field(ge=1, le=4)]

    @model_validator(mode="after")
    def validate_parallel_ceiling(self) -> ScenarioCompilerCeilings:
        if self.max_parallel_reads_per_run > self.max_read_calls_per_run:
            raise ValueError("parallel read ceiling cannot exceed the read-call ceiling")
        return self


class ScenarioCatalogTool(ContractModel):
    """Tenant-filtered safe tool metadata; runtime handlers are never exposed."""

    tool_ref: VersionedRef
    input_schema_ref: VersionedRef
    output_schema_ref: VersionedRef
    input_artifact_kinds: Annotated[tuple[ArtifactKind, ...], Field(max_length=16)] = ()
    purposes: Annotated[tuple[PurposeText, ...], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def validate_catalog_tool(self) -> ScenarioCatalogTool:
        if self.tool_ref.kind != "tool":
            raise ValueError("scenario catalog entry must reference a tool")
        if self.input_schema_ref.kind != "tool-input-schema":
            raise ValueError("scenario catalog entry must pin an input schema")
        if self.output_schema_ref.kind != "tool-output-schema":
            raise ValueError("scenario catalog entry must pin an output schema")
        if len(self.purposes) != len(set(self.purposes)):
            raise ValueError("scenario catalog entry cannot repeat a purpose")
        return self


class ScenarioReadCapability(ContractModel):
    """Exact server-owned permission to bind one intent to one read purpose."""

    intent_id: IntentId
    tool_ref: VersionedRef
    purpose: PurposeText

    @model_validator(mode="after")
    def validate_tool_ref(self) -> ScenarioReadCapability:
        if self.tool_ref.kind != "tool":
            raise ValueError("scenario read capability must reference a tool")
        return self


class ScenarioCatalogBaseProfile(ContractModel):
    profile_id: ScenarioAuthoringId
    allowed_intents: Annotated[
        tuple[IntentId, ...],
        Field(min_length=1, max_length=len(IntentId)),
    ]
    read_capabilities: Annotated[
        tuple[ScenarioReadCapability, ...],
        Field(max_length=64),
    ] = ()

    @model_validator(mode="after")
    def validate_profile(self) -> ScenarioCatalogBaseProfile:
        if len(self.allowed_intents) != len(set(self.allowed_intents)):
            raise ValueError("scenario base profile cannot repeat an intent")
        if any(
            capability.intent_id not in self.allowed_intents
            for capability in self.read_capabilities
        ):
            raise ValueError("scenario read capability uses an intent outside the base profile")
        capability_keys = [
            (capability.intent_id, capability.tool_ref, capability.purpose)
            for capability in self.read_capabilities
        ]
        if len(capability_keys) != len(set(capability_keys)):
            raise ValueError("scenario base profile cannot repeat a read capability")
        return self


class ScenarioCompilerCatalog(ContractModel):
    tenant_id: OpaqueId
    compiler_ref: VersionedRef
    base_profiles: Annotated[
        tuple[ScenarioCatalogBaseProfile, ...],
        Field(min_length=1, max_length=16),
    ]
    tools: Annotated[tuple[ScenarioCatalogTool, ...], Field(max_length=64)] = ()
    ceilings: ScenarioCompilerCeilings

    @model_validator(mode="after")
    def validate_catalog(self) -> ScenarioCompilerCatalog:
        if self.compiler_ref.kind != "scenario-compiler":
            raise ValueError("scenario catalog must pin a scenario compiler")
        profile_ids = [profile.profile_id for profile in self.base_profiles]
        if len(profile_ids) != len(set(profile_ids)):
            raise ValueError("scenario compiler catalog cannot repeat a base profile")
        tool_refs = [tool.tool_ref for tool in self.tools]
        if len(tool_refs) != len(set(tool_refs)):
            raise ValueError("scenario compiler catalog cannot repeat a tool ref")
        tools_by_ref = {tool.tool_ref: tool for tool in self.tools}
        capability_purposes: set[tuple[VersionedRef, str]] = set()
        for profile in self.base_profiles:
            for capability in profile.read_capabilities:
                tool = tools_by_ref.get(capability.tool_ref)
                if tool is None or capability.purpose not in tool.purposes:
                    raise ValueError(
                        "scenario catalog capability is not backed by a visible tool purpose"
                    )
                capability_purposes.add((capability.tool_ref, capability.purpose))
        tool_purposes = {
            (tool.tool_ref, purpose)
            for tool in self.tools
            for purpose in tool.purposes
        }
        if capability_purposes != tool_purposes:
            raise ValueError("scenario catalog contains an orphan tool purpose")
        return self


class ScenarioCompilationStatus(StrEnum):
    COMPILED = "compiled"
    REJECTED = "rejected"


class ScenarioCompilationAudit(ContractModel):
    """Content-free trace sufficient to reproduce and inspect a compilation."""

    compilation_id: OpaqueId
    tenant_id: OpaqueId
    compiler_ref: VersionedRef
    base_profile_id: ScenarioAuthoringId
    draft_fingerprint: Fingerprint
    catalog_fingerprint: Fingerprint
    created_at: UtcDateTime

    @model_validator(mode="after")
    def validate_compiler_ref(self) -> ScenarioCompilationAudit:
        if self.compiler_ref.kind != "scenario-compiler":
            raise ValueError("scenario compilation audit must pin a scenario compiler")
        return self


class ScenarioCompilation(ContractModel):
    status: ScenarioCompilationStatus
    audit_trace: ScenarioCompilationAudit
    diagnostics: Annotated[
        tuple[ScenarioCompilationDiagnostic, ...],
        Field(max_length=32),
    ] = ()
    scenario: ScenarioDefinition | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> ScenarioCompilation:
        if self.status == ScenarioCompilationStatus.COMPILED:
            if self.scenario is None or self.diagnostics:
                raise ValueError("compiled scenario outcome must contain only the scenario")
            if self.scenario.tenant_id != self.audit_trace.tenant_id:
                raise ValueError("compiled scenario crossed the audited tenant scope")
            if (
                self.scenario.lifecycle_status != ScenarioLifecycleStatus.INACTIVE
                or self.scenario.publication_status != ScenarioPublicationStatus.DRAFT
            ):
                raise ValueError("compiled scenario outcome must remain an inactive draft")
        elif self.scenario is not None or not self.diagnostics:
            raise ValueError("rejected scenario outcome must contain diagnostics only")
        return self
