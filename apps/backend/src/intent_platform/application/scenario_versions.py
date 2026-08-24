from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Protocol

from pydantic import Field, StringConstraints, model_validator

from intent_platform.application.read_planner import ScenarioRepository
from intent_platform.domain.base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    SchemaVersion,
    UtcDateTime,
    VersionedRef,
)
from intent_platform.domain.scenario_lifecycle import (
    ScenarioLifecycleExecution,
    ScenarioLifecycleReceipt,
)
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)

ScenarioAssignmentKey = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,79}$"),
]

READ_RUNTIME_ASSIGNMENT = "read-runtime"
ACTION_RUNTIME_ASSIGNMENT = "action-runtime"


class ScenarioRuntimeLane(StrEnum):
    READ = READ_RUNTIME_ASSIGNMENT
    ACTION = ACTION_RUNTIME_ASSIGNMENT


class ScenarioVersionProvenance(StrEnum):
    AUTHORITY_FREE = "authority-free"
    CODE_OWNED = "code-owned"


class ScenarioStoreError(RuntimeError):
    """A durable scenario operation could not uphold its storage contract."""


class ScenarioStoreScopeMismatch(ScenarioStoreError):
    """A caller or stored document crossed the repository tenant fence."""


class ScenarioStoreContractError(ScenarioStoreError):
    """Persisted scenario material is malformed or internally inconsistent."""


class ScenarioVersionNotFound(ScenarioStoreError):
    """An exact immutable scenario version does not exist in this tenant."""


class ScenarioVersionConflict(ScenarioStoreError):
    """A scenario state compare-and-set or immutable insert lost a race."""


class ScenarioIdempotencyConflict(ScenarioStoreError):
    """An idempotency key was reused for different lifecycle material."""


class ScenarioVersionRecord(ContractModel):
    """Immutable definition content plus its separately revisioned runtime state.

    ``definition`` is always the compiler-safe inactive draft. Publication and
    lifecycle are overlaid from a distinct state projection, so changing either
    never rewrites the versioned definition or changes its content fingerprint.
    """

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    lane: ScenarioRuntimeLane
    provenance: ScenarioVersionProvenance
    definition: ScenarioDefinition
    definition_fingerprint: Fingerprint
    lifecycle_status: ScenarioLifecycleStatus
    publication_status: ScenarioPublicationStatus
    state_revision: Annotated[int, Field(ge=1)]
    created_at: UtcDateTime
    updated_at: UtcDateTime

    @model_validator(mode="after")
    def validate_record(self) -> ScenarioVersionRecord:
        if self.definition.tenant_id != self.tenant_id:
            raise ValueError("stored scenario definition crossed tenant scope")
        if (
            self.definition.lifecycle_status != ScenarioLifecycleStatus.INACTIVE
            or self.definition.publication_status
            != ScenarioPublicationStatus.DRAFT
        ):
            raise ValueError("stored scenario definition content must remain an inactive draft")
        if self.definition.canonical_fingerprint() != self.definition_fingerprint:
            raise ValueError("stored scenario definition fingerprint does not match its content")
        _require_lane_compatible_definition(
            self.definition,
            lane=self.lane,
            provenance=self.provenance,
        )
        if self.lifecycle_status == ScenarioLifecycleStatus.ACTIVE:
            if self.publication_status != ScenarioPublicationStatus.PUBLISHED:
                raise ValueError("an active scenario version must be published")
        elif self.lifecycle_status == ScenarioLifecycleStatus.REVOKED:
            if self.publication_status != ScenarioPublicationStatus.PUBLISHED:
                raise ValueError("a revoked scenario version must have been published")
        elif (
            self.publication_status == ScenarioPublicationStatus.DRAFT
            and self.lifecycle_status != ScenarioLifecycleStatus.INACTIVE
        ):
            raise ValueError("a draft scenario version must be inactive")
        if self.updated_at < self.created_at:
            raise ValueError("scenario version state cannot predate its creation")
        return self

    @property
    def scenario_ref(self) -> VersionedRef:
        return self.definition.scenario_ref

    def resolved_definition(self) -> ScenarioDefinition:
        """Build the exact runtime definition from immutable content and state."""

        payload = self.definition.model_dump(mode="python")
        payload.update(
            {
                "lifecycle_status": self.lifecycle_status,
                "publication_status": self.publication_status,
            }
        )
        return ScenarioDefinition.model_validate(payload)


class ScenarioAssignment(ContractModel):
    """Revisioned pointer to the sole runtime-active version for one lane."""

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    assignment_key: ScenarioAssignmentKey
    scenario_ref: VersionedRef | None
    scenario_state_revision: Annotated[int | None, Field(ge=1)] = None
    assignment_revision: Annotated[int, Field(ge=1)]
    created_at: UtcDateTime
    updated_at: UtcDateTime

    @model_validator(mode="after")
    def validate_assignment(self) -> ScenarioAssignment:
        if (self.scenario_ref is None) != (self.scenario_state_revision is None):
            raise ValueError("scenario assignment ref and state revision must move together")
        if self.scenario_ref is not None and self.scenario_ref.kind != "scenario":
            raise ValueError("scenario assignment must reference a scenario")
        if self.updated_at < self.created_at:
            raise ValueError("scenario assignment cannot predate its creation")
        return self


class ScenarioVersionPage(ContractModel):
    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    lane: ScenarioRuntimeLane
    items: Annotated[tuple[ScenarioVersionRecord, ...], Field(max_length=100)] = ()
    next_after_scenario_ref: VersionedRef | None = None

    @model_validator(mode="after")
    def validate_page(self) -> ScenarioVersionPage:
        if any(item.tenant_id != self.tenant_id for item in self.items):
            raise ValueError("scenario version page crossed tenant scope")
        if any(item.lane != self.lane for item in self.items):
            raise ValueError("scenario version page crossed runtime lane")
        keys = tuple(_ref_sort_key(item.scenario_ref) for item in self.items)
        if keys != tuple(sorted(keys)) or len(keys) != len(set(keys)):
            raise ValueError("scenario version page must be unique and stably ordered")
        if self.next_after_scenario_ref is not None and not self.items:
            raise ValueError("an empty scenario version page cannot carry a cursor")
        if (
            self.next_after_scenario_ref is not None
            and self.next_after_scenario_ref != self.items[-1].scenario_ref
        ):
            raise ValueError("scenario version page cursor must name its final item")
        return self


class ScenarioLifecycleLedgerRecord(ContractModel):
    """The exact authorized execution and durable receipt for one mutation."""

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    lane: ScenarioRuntimeLane
    idempotency_key: OpaqueId
    execution_fingerprint: Fingerprint
    stable_execution_fingerprint: Fingerprint
    execution: ScenarioLifecycleExecution
    receipt: ScenarioLifecycleReceipt

    @model_validator(mode="after")
    def validate_ledger(self) -> ScenarioLifecycleLedgerRecord:
        command = self.execution.command
        if self.execution.proposal.tenant_id != self.tenant_id:
            raise ValueError("scenario lifecycle ledger crossed tenant scope")
        if command.idempotency_key != self.idempotency_key:
            raise ValueError("scenario lifecycle ledger changed idempotency key")
        if self.execution.canonical_fingerprint() != self.execution_fingerprint:
            raise ValueError("scenario lifecycle execution fingerprint mismatch")
        if self.execution.stable_fingerprint() != self.stable_execution_fingerprint:
            raise ValueError("scenario lifecycle stable execution fingerprint mismatch")
        if (
            self.receipt.tenant_id != self.tenant_id
            or self.receipt.command_ref != command.to_ref()
            or self.receipt.operation != command.operation
            or self.receipt.scenario_ref != command.scenario_ref
            or self.receipt.idempotency_key != command.idempotency_key
        ):
            raise ValueError("scenario lifecycle receipt does not close its command")
        return self


class ScenarioVersionStore(ScenarioRepository, Protocol):
    """Tenant-scoped read side shared by API, worker, and lifecycle services.

    Lifecycle mutations are deliberately added by the P5-04 execution port: a
    storage adapter must not offer actor/reason shortcuts around the mandatory
    Proposal -> AuthorizationRecord -> Command -> Receipt chain.
    """

    @property
    def tenant_id(self) -> str: ...

    @property
    def assignment_key(self) -> str: ...

    @property
    def lane(self) -> ScenarioRuntimeLane: ...

    def get_version(self, scenario_ref: VersionedRef) -> ScenarioVersionRecord | None: ...

    def list_versions(
        self,
        *,
        after_scenario_ref: VersionedRef | None,
        limit: int,
    ) -> ScenarioVersionPage: ...

    def get_active_assignment(self) -> ScenarioAssignment | None: ...

    def get_active_definition(self) -> ScenarioDefinition | None: ...

    def execute_lifecycle(
        self,
        execution: ScenarioLifecycleExecution,
        *,
        definition: ScenarioDefinition | None,
        completed_at: UtcDateTime,
    ) -> ScenarioLifecycleReceipt: ...


def immutable_scenario_definition(scenario: ScenarioDefinition) -> ScenarioDefinition:
    """Normalize a trusted version to the only shape persisted as content."""

    if not isinstance(scenario, ScenarioDefinition):
        raise TypeError("scenario version content requires a strict ScenarioDefinition")
    payload = scenario.model_dump(mode="python")
    payload.update(
        {
            "lifecycle_status": ScenarioLifecycleStatus.INACTIVE,
            "publication_status": ScenarioPublicationStatus.DRAFT,
        }
    )
    return ScenarioDefinition.model_validate(payload)


def scenario_version_provenance_for_lane(
    lane: ScenarioRuntimeLane,
) -> ScenarioVersionProvenance:
    if lane == ScenarioRuntimeLane.READ:
        return ScenarioVersionProvenance.AUTHORITY_FREE
    return ScenarioVersionProvenance.CODE_OWNED


def require_lane_compatible_definition(
    definition: ScenarioDefinition,
    *,
    lane: ScenarioRuntimeLane,
    provenance: ScenarioVersionProvenance,
) -> None:
    """Reject authority material in READ and authority-free material in ACTION."""

    try:
        _require_lane_compatible_definition(
            definition,
            lane=lane,
            provenance=provenance,
        )
    except ValueError as exc:
        raise ScenarioStoreContractError(str(exc)) from exc


def _require_lane_compatible_definition(
    definition: ScenarioDefinition,
    *,
    lane: ScenarioRuntimeLane,
    provenance: ScenarioVersionProvenance,
) -> None:
    lock = definition.dependency_lock
    if lane == ScenarioRuntimeLane.READ:
        if provenance != ScenarioVersionProvenance.AUTHORITY_FREE:
            raise ValueError("read-runtime scenario provenance must be authority-free")
        if any(
            (
                lock.authenticators,
                lock.approval_roles,
                lock.actions,
                lock.action_bindings,
            )
        ):
            raise ValueError("read-runtime scenario cannot carry action authority")
        return
    if lane != ScenarioRuntimeLane.ACTION:
        raise ValueError("scenario runtime lane is unsupported")
    if provenance != ScenarioVersionProvenance.CODE_OWNED:
        raise ValueError("action-runtime scenario provenance must be code-owned")
    if not lock.authenticators or not lock.actions or not lock.action_bindings:
        raise ValueError("action-runtime scenario requires pinned action authority")
    if {binding.action_ref for binding in lock.action_bindings} != set(lock.actions):
        raise ValueError("action-runtime scenario must bind every pinned action")


def _ref_sort_key(ref: VersionedRef) -> tuple[str, str, str, str]:
    return (ref.kind, ref.definition_id, ref.version, ref.fingerprint)
