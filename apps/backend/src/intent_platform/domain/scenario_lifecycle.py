from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    ReasonCode,
    SchemaVersion,
    UtcDateTime,
    VersionedRef,
    fingerprint_text,
)
from .enums import AuthorizationDecision, ReceiptStatus

LifecycleArtifactKind = Annotated[
    str,
    StringConstraints(pattern=r"^scenario_lifecycle_(proposal|authorization|command|receipt)$"),
]


class ScenarioAdminRole(StrEnum):
    TESTER = "tester"
    OWNER = "owner"


class ScenarioAdminPrincipal(ContractModel):
    """Server-authenticated actor; request payloads never supply this authority."""

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    actor_id: OpaqueId
    role: ScenarioAdminRole
    authenticator_ref: VersionedRef
    authenticated_at: UtcDateTime

    @model_validator(mode="after")
    def validate_authenticator(self) -> ScenarioAdminPrincipal:
        if self.authenticator_ref.kind != "authenticator":
            raise ValueError("scenario admin principal requires an authenticator")
        return self


class ScenarioLifecycleOperation(StrEnum):
    CREATE_DRAFT = "create_draft"
    PUBLISH = "publish"
    ACTIVATE = "activate"
    ROLLBACK = "rollback"
    REVOKE = "revoke"


def role_allows_operation(
    role: ScenarioAdminRole,
    operation: ScenarioLifecycleOperation,
) -> bool:
    if role == ScenarioAdminRole.OWNER:
        return True
    return operation == ScenarioLifecycleOperation.CREATE_DRAFT


class ScenarioLifecycleArtifactRef(ContractModel):
    schema_version: SchemaVersion = "1.0"
    artifact_id: OpaqueId
    artifact_kind: LifecycleArtifactKind
    tenant_id: OpaqueId
    fingerprint: Fingerprint


class ScenarioLifecycleProposal(ContractModel):
    schema_version: SchemaVersion = "1.0"
    proposal_id: OpaqueId
    tenant_id: OpaqueId
    actor_id: OpaqueId
    actor_role: ScenarioAdminRole
    authenticator_ref: VersionedRef
    authenticated_at: UtcDateTime
    operation: ScenarioLifecycleOperation
    scenario_ref: VersionedRef
    expected_revision: Annotated[int | None, Field(ge=1)] = None
    idempotency_key: OpaqueId
    reason_code: ReasonCode
    requested_at: UtcDateTime
    definition_fingerprint: Fingerprint | None = None

    @model_validator(mode="after")
    def validate_proposal(self) -> ScenarioLifecycleProposal:
        if self.scenario_ref.kind != "scenario":
            raise ValueError("scenario lifecycle proposal must target a scenario")
        if self.authenticator_ref.kind != "authenticator":
            raise ValueError("scenario lifecycle proposal requires an authenticator")
        if self.authenticated_at > self.requested_at:
            raise ValueError("scenario lifecycle proposal predates authentication")
        if self.operation == ScenarioLifecycleOperation.CREATE_DRAFT:
            if self.expected_revision is not None or self.definition_fingerprint is None:
                raise ValueError("create-draft proposal must carry only a definition fingerprint")
        elif self.expected_revision is None or self.definition_fingerprint is not None:
            raise ValueError("scenario transition proposal requires an expected revision")
        if self.proposal_id != expected_scenario_proposal_id(
            tenant_id=self.tenant_id,
            actor_id=self.actor_id,
            actor_role=self.actor_role,
            authenticator_ref=self.authenticator_ref,
            operation=self.operation,
            scenario_ref=self.scenario_ref,
            expected_revision=self.expected_revision,
            idempotency_key=self.idempotency_key,
            reason_code=self.reason_code,
            definition_fingerprint=self.definition_fingerprint,
        ):
            raise ValueError("scenario lifecycle proposal id is not deterministic")
        return self

    def to_ref(self) -> ScenarioLifecycleArtifactRef:
        return ScenarioLifecycleArtifactRef(
            artifact_id=self.proposal_id,
            artifact_kind="scenario_lifecycle_proposal",
            tenant_id=self.tenant_id,
            fingerprint=self.stable_fingerprint(),
        )

    def stable_fingerprint(self) -> Fingerprint:
        """Fingerprint request authority/material while excluding audit clocks."""

        return fingerprint_text(
            "\x1f".join(
                (
                    self.schema_version,
                    self.tenant_id,
                    self.actor_id,
                    self.actor_role.value,
                    self.authenticator_ref.canonical_fingerprint(),
                    self.operation.value,
                    self.scenario_ref.canonical_fingerprint(),
                    str(self.expected_revision or 0),
                    self.idempotency_key,
                    self.reason_code,
                    self.definition_fingerprint or "",
                )
            )
        )


class ScenarioLifecycleAuthorizationRecord(ContractModel):
    schema_version: SchemaVersion = "1.0"
    authorization_id: OpaqueId
    tenant_id: OpaqueId
    proposal_ref: ScenarioLifecycleArtifactRef
    proposal_fingerprint: Fingerprint
    operation: ScenarioLifecycleOperation
    actor_id: OpaqueId
    checked_role: ScenarioAdminRole
    authenticator_ref: VersionedRef
    decision: AuthorizationDecision
    policy_ref: VersionedRef
    reason_code: ReasonCode
    checked_at: UtcDateTime
    valid_until: UtcDateTime

    @model_validator(mode="after")
    def validate_authorization(self) -> ScenarioLifecycleAuthorizationRecord:
        if self.proposal_ref.artifact_kind != "scenario_lifecycle_proposal":
            raise ValueError("scenario authorization must reference a lifecycle proposal")
        if self.proposal_ref.tenant_id != self.tenant_id:
            raise ValueError("scenario authorization crossed tenant scope")
        if self.proposal_ref.fingerprint != self.proposal_fingerprint:
            raise ValueError("scenario authorization proposal fingerprint mismatch")
        if self.policy_ref.kind != "scenario-lifecycle-policy":
            raise ValueError("scenario authorization requires a lifecycle policy")
        if self.authenticator_ref.kind != "authenticator":
            raise ValueError("scenario authorization requires an authenticator")
        if self.valid_until <= self.checked_at:
            raise ValueError("scenario authorization must expire after it is checked")
        allowed = role_allows_operation(self.checked_role, self.operation)
        if (self.decision == AuthorizationDecision.ALLOWED) != allowed:
            raise ValueError("scenario authorization contradicts the checked role")
        if self.authorization_id != expected_scenario_authorization_id(
            tenant_id=self.tenant_id,
            proposal_ref=self.proposal_ref,
            policy_ref=self.policy_ref,
        ):
            raise ValueError("scenario authorization id is not deterministic")
        return self

    def to_ref(self) -> ScenarioLifecycleArtifactRef:
        return ScenarioLifecycleArtifactRef(
            artifact_id=self.authorization_id,
            artifact_kind="scenario_lifecycle_authorization",
            tenant_id=self.tenant_id,
            fingerprint=self.stable_fingerprint(),
        )

    def stable_fingerprint(self) -> Fingerprint:
        """Fingerprint the authorization decision while excluding its validity clock."""

        return fingerprint_text(
            "\x1f".join(
                (
                    self.schema_version,
                    self.tenant_id,
                    self.proposal_ref.canonical_fingerprint(),
                    self.proposal_fingerprint,
                    self.operation.value,
                    self.actor_id,
                    self.checked_role.value,
                    self.authenticator_ref.canonical_fingerprint(),
                    self.decision.value,
                    self.policy_ref.canonical_fingerprint(),
                    self.reason_code,
                )
            )
        )


class ScenarioLifecycleCommand(ContractModel):
    schema_version: SchemaVersion = "1.0"
    command_id: OpaqueId
    tenant_id: OpaqueId
    operation: ScenarioLifecycleOperation
    scenario_ref: VersionedRef
    expected_revision: Annotated[int | None, Field(ge=1)] = None
    proposal_ref: ScenarioLifecycleArtifactRef
    authorization_ref: ScenarioLifecycleArtifactRef
    idempotency_key: OpaqueId
    deadline_at: UtcDateTime

    @model_validator(mode="after")
    def validate_command(self) -> ScenarioLifecycleCommand:
        if self.scenario_ref.kind != "scenario":
            raise ValueError("scenario lifecycle command must target a scenario")
        if self.proposal_ref.artifact_kind != "scenario_lifecycle_proposal":
            raise ValueError("scenario lifecycle command requires its proposal")
        if self.authorization_ref.artifact_kind != "scenario_lifecycle_authorization":
            raise ValueError("scenario lifecycle command requires its authorization")
        if any(
            ref.tenant_id != self.tenant_id
            for ref in (self.proposal_ref, self.authorization_ref)
        ):
            raise ValueError("scenario lifecycle command crossed tenant scope")
        if self.operation == ScenarioLifecycleOperation.CREATE_DRAFT:
            if self.expected_revision is not None:
                raise ValueError("create-draft command cannot expect a stored revision")
        elif self.expected_revision is None:
            raise ValueError("scenario transition command requires an expected revision")
        if self.command_id != expected_scenario_command_id(
            tenant_id=self.tenant_id,
            proposal_ref=self.proposal_ref,
            authorization_ref=self.authorization_ref,
        ):
            raise ValueError("scenario lifecycle command id is not deterministic")
        return self

    def to_ref(self) -> ScenarioLifecycleArtifactRef:
        return ScenarioLifecycleArtifactRef(
            artifact_id=self.command_id,
            artifact_kind="scenario_lifecycle_command",
            tenant_id=self.tenant_id,
            fingerprint=self.stable_fingerprint(),
        )

    def stable_fingerprint(self) -> Fingerprint:
        """Fingerprint command material while excluding its delivery deadline."""

        return fingerprint_text(
            "\x1f".join(
                (
                    self.schema_version,
                    self.tenant_id,
                    self.operation.value,
                    self.scenario_ref.canonical_fingerprint(),
                    str(self.expected_revision or 0),
                    self.proposal_ref.canonical_fingerprint(),
                    self.authorization_ref.canonical_fingerprint(),
                    self.idempotency_key,
                )
            )
        )


class ScenarioLifecycleExecution(ContractModel):
    schema_version: SchemaVersion = "1.0"
    proposal: ScenarioLifecycleProposal
    authorization: ScenarioLifecycleAuthorizationRecord
    command: ScenarioLifecycleCommand

    @model_validator(mode="after")
    def validate_chain(self) -> ScenarioLifecycleExecution:
        if self.authorization.decision != AuthorizationDecision.ALLOWED:
            raise ValueError("a denied scenario authorization cannot produce a command")
        if self.authorization.proposal_ref != self.proposal.to_ref():
            raise ValueError("scenario authorization does not match its proposal")
        if self.command.proposal_ref != self.proposal.to_ref():
            raise ValueError("scenario command does not match its proposal")
        if self.command.authorization_ref != self.authorization.to_ref():
            raise ValueError("scenario command does not match its authorization")
        if any(
            value != self.proposal.tenant_id
            for value in (self.authorization.tenant_id, self.command.tenant_id)
        ):
            raise ValueError("scenario lifecycle chain crossed tenant scope")
        if any(
            operation != self.proposal.operation
            for operation in (self.authorization.operation, self.command.operation)
        ):
            raise ValueError("scenario lifecycle chain changed operation")
        if (
            self.authorization.actor_id != self.proposal.actor_id
            or self.authorization.checked_role != self.proposal.actor_role
            or self.authorization.authenticator_ref != self.proposal.authenticator_ref
        ):
            raise ValueError("scenario authorization changed the proposed actor authority")
        if self.authorization.checked_at < self.proposal.requested_at:
            raise ValueError("scenario authorization predates its proposal")
        if self.command.scenario_ref != self.proposal.scenario_ref:
            raise ValueError("scenario lifecycle chain changed target version")
        if self.command.expected_revision != self.proposal.expected_revision:
            raise ValueError("scenario lifecycle chain changed expected revision")
        if self.command.idempotency_key != self.proposal.idempotency_key:
            raise ValueError("scenario lifecycle chain changed idempotency key")
        if self.command.deadline_at > self.authorization.valid_until:
            raise ValueError("scenario lifecycle command outlives its authorization")
        if self.command.deadline_at <= self.authorization.checked_at:
            raise ValueError("scenario lifecycle command deadline is already expired")
        return self

    def stable_fingerprint(self) -> Fingerprint:
        """Stable idempotency identity for retries with fresh audit timestamps."""

        return fingerprint_text(
            "\x1f".join((self.schema_version, self.command.stable_fingerprint()))
        )


class ScenarioLifecycleReceipt(ContractModel):
    schema_version: SchemaVersion = "1.0"
    receipt_id: OpaqueId
    tenant_id: OpaqueId
    command_ref: ScenarioLifecycleArtifactRef
    operation: ScenarioLifecycleOperation
    scenario_ref: VersionedRef
    idempotency_key: OpaqueId
    status: ReceiptStatus
    before_revision: Annotated[int, Field(ge=0)]
    after_revision: Annotated[int, Field(ge=0)]
    result_fingerprint: Fingerprint | None = None
    result_code: ReasonCode
    completed_at: UtcDateTime

    @model_validator(mode="after")
    def validate_receipt(self) -> ScenarioLifecycleReceipt:
        if self.command_ref.artifact_kind != "scenario_lifecycle_command":
            raise ValueError("scenario lifecycle receipt must reference a command")
        if self.command_ref.tenant_id != self.tenant_id:
            raise ValueError("scenario lifecycle receipt crossed tenant scope")
        if self.scenario_ref.kind != "scenario":
            raise ValueError("scenario lifecycle receipt must target a scenario")
        if self.status == ReceiptStatus.COMPLETED:
            if self.after_revision != self.before_revision + 1:
                raise ValueError(
                    "completed scenario receipt must advance exactly one revision"
                )
            if self.result_fingerprint is None:
                raise ValueError("completed scenario receipt requires a result fingerprint")
        else:
            if self.after_revision != self.before_revision:
                raise ValueError("non-completed scenario receipt cannot attest a state change")
            if self.result_fingerprint is not None:
                raise ValueError(
                    "non-completed scenario receipt cannot attest a result fingerprint"
                )
        if self.receipt_id != expected_scenario_receipt_id(
            tenant_id=self.tenant_id,
            command_ref=self.command_ref,
        ):
            raise ValueError("scenario lifecycle receipt id is not deterministic")
        return self

    def to_ref(self) -> ScenarioLifecycleArtifactRef:
        return ScenarioLifecycleArtifactRef(
            artifact_id=self.receipt_id,
            artifact_kind="scenario_lifecycle_receipt",
            tenant_id=self.tenant_id,
            fingerprint=self.canonical_fingerprint(),
        )


def expected_scenario_proposal_id(
    *,
    tenant_id: str,
    actor_id: str,
    actor_role: ScenarioAdminRole,
    authenticator_ref: VersionedRef,
    operation: ScenarioLifecycleOperation,
    scenario_ref: VersionedRef,
    expected_revision: int | None,
    idempotency_key: str,
    reason_code: str,
    definition_fingerprint: str | None,
) -> str:
    return "scenario-proposal-" + fingerprint_text(
        "\x1f".join(
            (
                "1.0",
                tenant_id,
                actor_id,
                actor_role.value,
                authenticator_ref.canonical_fingerprint(),
                operation.value,
                scenario_ref.canonical_fingerprint(),
                str(expected_revision or 0),
                idempotency_key,
                reason_code,
                definition_fingerprint or "",
            )
        )
    )[:32]


def expected_scenario_authorization_id(
    *,
    tenant_id: str,
    proposal_ref: ScenarioLifecycleArtifactRef,
    policy_ref: VersionedRef,
) -> str:
    return "scenario-authorization-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                proposal_ref.canonical_fingerprint(),
                policy_ref.canonical_fingerprint(),
            )
        )
    )[:32]


def expected_scenario_command_id(
    *,
    tenant_id: str,
    proposal_ref: ScenarioLifecycleArtifactRef,
    authorization_ref: ScenarioLifecycleArtifactRef,
) -> str:
    return "scenario-command-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                proposal_ref.canonical_fingerprint(),
                authorization_ref.canonical_fingerprint(),
            )
        )
    )[:32]


def expected_scenario_receipt_id(
    *,
    tenant_id: str,
    command_ref: ScenarioLifecycleArtifactRef,
) -> str:
    return "scenario-receipt-" + fingerprint_text(
        "\x1f".join((tenant_id, command_ref.canonical_fingerprint()))
    )[:32]
