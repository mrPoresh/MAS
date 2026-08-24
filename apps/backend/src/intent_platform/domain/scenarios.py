from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .base import ContractModel, OpaqueId, VersionedRef
from .context import DependencyLock
from .enums import IntentId
from .limits import ExecutionLimits

PurposeText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=240),
]
ArtifactKind = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,79}$"),
]


class ScenarioLifecycleStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    REVOKED = "revoked"


class ScenarioPublicationStatus(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"


class ScenarioReadBinding(ContractModel):
    """A bounded, version-pinned read declared by a scenario definition."""

    binding_id: OpaqueId
    intent_id: IntentId
    tool_ref: VersionedRef
    purpose: PurposeText
    input_schema_ref: VersionedRef
    output_schema_ref: VersionedRef
    argument_artifact_kinds: Annotated[tuple[ArtifactKind, ...], Field(max_length=16)] = ()
    depends_on: Annotated[
        tuple[OpaqueId, ...],
        Field(max_length=ExecutionLimits.PLATFORM_MAX_READ_CALLS),
    ] = ()
    timeout_ms: Annotated[int, Field(ge=1, le=30_000)] = 5_000
    output_limit_bytes: Annotated[int, Field(ge=1, le=1_000_000)] = 64_000

    @model_validator(mode="after")
    def validate_binding(self) -> ScenarioReadBinding:
        if self.tool_ref.kind != "tool":
            raise ValueError("scenario read binding must reference a tool")
        if self.input_schema_ref.kind != "tool-input-schema":
            raise ValueError("scenario read binding must pin a tool input schema")
        if self.output_schema_ref.kind != "tool-output-schema":
            raise ValueError("scenario read binding must pin a tool output schema")
        if self.binding_id in self.depends_on:
            raise ValueError("scenario read binding cannot depend on itself")
        if len(self.depends_on) != len(set(self.depends_on)):
            raise ValueError("scenario read binding cannot repeat a dependency")
        return self


class ScenarioDefinition(ContractModel):
    """Immutable scenario version; drafts may exist but cannot be resolved for a run."""

    tenant_id: OpaqueId
    scenario_ref: VersionedRef
    lifecycle_status: ScenarioLifecycleStatus
    publication_status: ScenarioPublicationStatus
    supported_intents: Annotated[
        tuple[IntentId, ...],
        Field(min_length=1, max_length=len(IntentId)),
    ]
    dependency_lock: DependencyLock
    read_bindings: Annotated[
        tuple[ScenarioReadBinding, ...],
        Field(max_length=32),
    ] = ()

    @model_validator(mode="after")
    def validate_definition(self) -> ScenarioDefinition:
        if self.scenario_ref.kind != "scenario":
            raise ValueError("scenario definition must have a scenario reference")
        if self.dependency_lock.scenario != self.scenario_ref:
            raise ValueError("scenario definition must pin its dependency lock")
        if len(self.supported_intents) != len(set(self.supported_intents)):
            raise ValueError("scenario definition cannot repeat a supported intent")

        binding_ids = [binding.binding_id for binding in self.read_bindings]
        if len(binding_ids) != len(set(binding_ids)):
            raise ValueError("scenario definition cannot repeat a read binding id")
        bindings_by_id = {binding.binding_id: binding for binding in self.read_bindings}
        for binding in self.read_bindings:
            if binding.intent_id not in self.supported_intents:
                raise ValueError("scenario read binding uses an unsupported intent")
            if binding.tool_ref not in self.dependency_lock.tools:
                raise ValueError("scenario read binding uses a tool outside the dependency lock")
            if any(dependency not in bindings_by_id for dependency in binding.depends_on):
                raise ValueError("scenario read binding depends on an unknown binding")

        self._validate_read_graph(bindings_by_id)
        return self

    def _validate_read_graph(
        self,
        bindings_by_id: dict[str, ScenarioReadBinding],
    ) -> None:
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(binding_id: str) -> None:
            if binding_id in visiting:
                raise ValueError("scenario read graph must be acyclic")
            if binding_id in visited:
                return
            visiting.add(binding_id)
            for dependency in bindings_by_id[binding_id].depends_on:
                visit(dependency)
            visiting.remove(binding_id)
            visited.add(binding_id)

        for binding_id in bindings_by_id:
            visit(binding_id)

        for binding in self.read_bindings:
            for dependency_id in binding.depends_on:
                dependency = bindings_by_id[dependency_id]
                if dependency.depends_on:
                    raise ValueError("scenario read dependency depth cannot exceed one")
                if dependency.intent_id != binding.intent_id:
                    raise ValueError("scenario reads cannot depend across intent owners")


class ReadToolGrant(ContractModel):
    tenant_id: OpaqueId
    purposes: Annotated[tuple[PurposeText, ...], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def reject_duplicate_purposes(self) -> ReadToolGrant:
        if len(self.purposes) != len(set(self.purposes)):
            raise ValueError("read tool grant cannot repeat a purpose")
        return self


class ReadToolDefinition(ContractModel):
    """Allowlisted read contract with exact schemas and tenant-purpose grants."""

    tool_ref: VersionedRef
    input_schema_ref: VersionedRef
    output_schema_ref: VersionedRef
    input_artifact_kinds: Annotated[tuple[ArtifactKind, ...], Field(max_length=16)] = ()
    output_artifact_kinds: Annotated[
        tuple[ArtifactKind, ...], Field(min_length=1, max_length=4)
    ] = ("evidence_item",)
    grants: Annotated[tuple[ReadToolGrant, ...], Field(min_length=1, max_length=64)]

    @model_validator(mode="after")
    def validate_definition(self) -> ReadToolDefinition:
        if self.tool_ref.kind != "tool":
            raise ValueError("read tool definition must reference a tool")
        if self.input_schema_ref.kind != "tool-input-schema":
            raise ValueError("read tool definition must pin an input schema")
        if self.output_schema_ref.kind != "tool-output-schema":
            raise ValueError("read tool definition must pin an output schema")
        if self.output_artifact_kinds != ("evidence_item",):
            raise ValueError("read tools may output only Evidence item references")
        grant_keys = [
            (grant.tenant_id, purpose)
            for grant in self.grants
            for purpose in grant.purposes
        ]
        if len(grant_keys) != len(set(grant_keys)):
            raise ValueError("read tool definition contains duplicate tenant-purpose grants")
        return self

    def grants_access(self, *, tenant_id: str, purpose: str) -> bool:
        return any(
            grant.tenant_id == tenant_id and purpose in grant.purposes
            for grant in self.grants
        )
