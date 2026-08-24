from __future__ import annotations

from datetime import datetime
from typing import Annotated, Protocol

from pydantic import Field, field_validator

from intent_platform.domain.base import VersionedRef
from intent_platform.domain.enums import IntentId
from intent_platform.domain.scenario_authoring import (
    ScenarioAuthoringId,
    ScenarioAuthoringVersion,
    ScenarioCompilation,
    ScenarioCompilerCatalog,
    ScenarioDraft,
    ScenarioDraftReadBinding,
)
from intent_platform.domain.scenarios import ArtifactKind, PurposeText

from .models import StrictApiModel


class ScenarioEditorCompiler(Protocol):
    """HTTP-facing subset of the pure scenario compiler."""

    def catalog_for(self, tenant_id: str) -> ScenarioCompilerCatalog: ...

    def compile(
        self,
        *,
        tenant_id: str,
        draft: ScenarioDraft,
        created_at: datetime,
    ) -> ScenarioCompilation: ...


class ScenarioEditorUnavailable(RuntimeError):
    """The API process has no safely composed scenario compiler."""


class AdminScenarioDraftReadBindingRequest(StrictApiModel):
    """Structured binding input; executable integration details are absent."""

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

    @field_validator("intent_id", mode="before")
    @classmethod
    def parse_intent_id(cls, value: object) -> object:
        return IntentId(value) if isinstance(value, str) else value

    @field_validator("argument_artifact_kinds", "depends_on", mode="before")
    @classmethod
    def accept_json_arrays(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    def to_domain(self) -> ScenarioDraftReadBinding:
        return ScenarioDraftReadBinding.model_validate(self.model_dump(mode="python"))


class AdminScenarioCompileRequest(StrictApiModel):
    """Authority-free scenario source; tenant scope comes only from authentication."""

    definition_id: ScenarioAuthoringId
    version: ScenarioAuthoringVersion
    base_profile_id: ScenarioAuthoringId
    supported_intents: Annotated[
        tuple[IntentId, ...],
        Field(min_length=1, max_length=len(IntentId)),
    ]
    read_bindings: Annotated[
        tuple[AdminScenarioDraftReadBindingRequest, ...],
        Field(max_length=32),
    ] = ()

    @field_validator("supported_intents", mode="before")
    @classmethod
    def parse_supported_intents(cls, value: object) -> object:
        values = tuple(value) if isinstance(value, list) else value
        if not isinstance(values, tuple):
            return values
        return tuple(IntentId(item) if isinstance(item, str) else item for item in values)

    @field_validator("read_bindings", mode="before")
    @classmethod
    def accept_binding_json_array(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    def to_domain(self) -> ScenarioDraft:
        return ScenarioDraft(
            definition_id=self.definition_id,
            version=self.version,
            base_profile_id=self.base_profile_id,
            supported_intents=self.supported_intents,
            read_bindings=tuple(binding.to_domain() for binding in self.read_bindings),
        )
