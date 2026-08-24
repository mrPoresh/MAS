from __future__ import annotations

from typing import Annotated

from pydantic import Field, model_validator

from intent_platform.application.scenario_versions import (
    ScenarioAssignment,
    ScenarioRuntimeLane,
    ScenarioVersionPage,
    ScenarioVersionProvenance,
    ScenarioVersionRecord,
)
from intent_platform.domain.base import (
    Fingerprint,
    OpaqueId,
    SchemaVersion,
    UtcDateTime,
    VersionedRef,
)
from intent_platform.domain.scenario_lifecycle import ScenarioLifecycleReceipt
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

from .models import StrictApiModel


class AdminScenarioVersionListQuery(StrictApiModel):
    after_definition_id: OpaqueId | None = None
    after_version: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    after_fingerprint: Fingerprint | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 25

    @model_validator(mode="after")
    def require_complete_cursor(self) -> AdminScenarioVersionListQuery:
        cursor_parts = (
            self.after_definition_id,
            self.after_version,
            self.after_fingerprint,
        )
        if any(part is not None for part in cursor_parts) and not all(
            part is not None for part in cursor_parts
        ):
            raise ValueError(
                "scenario version cursor requires definition, version, and fingerprint"
            )
        return self

    def cursor(self) -> VersionedRef | None:
        if self.after_definition_id is None:
            return None
        assert self.after_version is not None
        assert self.after_fingerprint is not None
        return VersionedRef(
            kind="scenario",
            definition_id=self.after_definition_id,
            version=self.after_version,
            fingerprint=self.after_fingerprint,
        )


class AdminScenarioLifecycleRequest(StrictApiModel):
    scenario_ref: VersionedRef
    expected_revision: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def require_scenario_ref(self) -> AdminScenarioLifecycleRequest:
        if self.scenario_ref.kind != "scenario":
            raise ValueError("scenario lifecycle request requires a scenario ref")
        return self


class AdminScenarioVersionResponse(StrictApiModel):
    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    lane: ScenarioRuntimeLane
    provenance: ScenarioVersionProvenance
    definition: ScenarioDefinition
    definition_fingerprint: Fingerprint
    record_fingerprint: Fingerprint
    lifecycle_status: ScenarioLifecycleStatus
    publication_status: ScenarioPublicationStatus
    state_revision: Annotated[int, Field(ge=0)]
    created_at: UtcDateTime
    updated_at: UtcDateTime

    @classmethod
    def from_record(cls, record: ScenarioVersionRecord) -> AdminScenarioVersionResponse:
        return cls.model_validate(
            record.model_dump(mode="python")
            | {"record_fingerprint": record.canonical_fingerprint()}
        )


class AdminScenarioVersionPageResponse(StrictApiModel):
    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    lane: ScenarioRuntimeLane
    items: Annotated[tuple[AdminScenarioVersionResponse, ...], Field(max_length=100)] = ()
    next_after_scenario_ref: VersionedRef | None = None

    @classmethod
    def from_page(cls, page: ScenarioVersionPage) -> AdminScenarioVersionPageResponse:
        return cls(
            tenant_id=page.tenant_id,
            lane=page.lane,
            items=tuple(AdminScenarioVersionResponse.from_record(item) for item in page.items),
            next_after_scenario_ref=page.next_after_scenario_ref,
        )


class AdminScenarioAssignmentResponse(StrictApiModel):
    schema_version: SchemaVersion = "1.0"
    assignment: ScenarioAssignment | None


class AdminScenarioLifecycleResponse(StrictApiModel):
    schema_version: SchemaVersion = "1.0"
    receipt: ScenarioLifecycleReceipt
    version: AdminScenarioVersionResponse | None = None
