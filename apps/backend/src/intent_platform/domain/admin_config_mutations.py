from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Protocol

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

AdminConfigArtifactKind = Annotated[
    str,
    StringConstraints(pattern=r"^admin_config_(proposal|authorization|command|receipt)$"),
]


class AdminConfigResourceKind(StrEnum):
    """Closed resource inventory for bounded admin configuration."""

    USER = "user"
    PROMOTION = "promotion"
    BONUS = "bonus"


class AdminConfigOperation(StrEnum):
    CREATE = "create"
    REPLACE_PROFILE = "replace_profile"
    SET_ACTIVE = "set_active"
    SET_ENABLED = "set_enabled"


class AdminConfigRole(StrEnum):
    TESTER = "tester"
    OWNER = "owner"


class AdminUserCreatePayloadSource(Protocol):
    """Stable semantic projection of a user record, excluding audit clocks."""

    @property
    def tenant_id(self) -> str: ...

    @property
    def user_id(self) -> str: ...

    @property
    def email(self) -> str: ...

    @property
    def country(self) -> str: ...

    @property
    def roles(self) -> tuple[str, ...]: ...

    @property
    def turnover(self) -> Decimal: ...

    @property
    def total_deposit(self) -> Decimal: ...

    @property
    def is_active(self) -> bool: ...

    @property
    def revision(self) -> int: ...


class AdminUserProfilePayloadSource(Protocol):
    """Closed mutable user profile projection; identity and audit fields stay outside it."""

    @property
    def country(self) -> str: ...

    @property
    def roles(self) -> tuple[str, ...]: ...

    @property
    def turnover(self) -> Decimal: ...

    @property
    def total_deposit(self) -> Decimal: ...


class AdminPromotionPresentationPayloadSource(Protocol):
    @property
    def language(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def description(self) -> str: ...


class AdminPromotionCreatePayloadSource(Protocol):
    """Stable semantic projection of the exact persisted promotion record."""

    @property
    def tenant_id(self) -> str: ...

    @property
    def promotion_id(self) -> str: ...

    @property
    def eligible_countries(self) -> tuple[str, ...]: ...

    @property
    def presentations(self) -> tuple[AdminPromotionPresentationPayloadSource, ...]: ...

    @property
    def enabled(self) -> bool: ...

    @property
    def active_from(self) -> datetime: ...

    @property
    def active_until(self) -> datetime | None: ...

    @property
    def revision(self) -> int: ...


class _AdminUserCreatePayload(ContractModel):
    resource_kind: AdminConfigResourceKind
    operation: AdminConfigOperation
    tenant_id: OpaqueId
    user_id: OpaqueId
    email: str
    country: str
    roles: tuple[str, ...]
    turnover: Decimal
    total_deposit: Decimal
    is_active: bool
    revision: Annotated[int, Field(ge=1)]


class _AdminUserProfilePayload(ContractModel):
    resource_kind: AdminConfigResourceKind
    operation: AdminConfigOperation
    country: str
    roles: tuple[str, ...]
    turnover: Decimal
    total_deposit: Decimal


class _AdminPromotionPresentationPayload(ContractModel):
    language: str
    name: str
    description: str


class _AdminPromotionCreatePayload(ContractModel):
    resource_kind: AdminConfigResourceKind
    operation: AdminConfigOperation
    tenant_id: OpaqueId
    promotion_id: OpaqueId
    eligible_countries: tuple[str, ...]
    presentations: tuple[_AdminPromotionPresentationPayload, ...]
    enabled: bool
    active_from: UtcDateTime
    active_until: UtcDateTime | None
    revision: Annotated[int, Field(ge=1)]


def admin_user_create_payload_fingerprint(
    record: AdminUserCreatePayloadSource,
) -> Fingerprint:
    """Fingerprint all persisted user semantics except server-owned audit clocks."""

    return _AdminUserCreatePayload(
        resource_kind=AdminConfigResourceKind.USER,
        operation=AdminConfigOperation.CREATE,
        tenant_id=record.tenant_id,
        user_id=record.user_id,
        email=record.email,
        country=record.country,
        roles=record.roles,
        turnover=record.turnover,
        total_deposit=record.total_deposit,
        is_active=record.is_active,
        revision=record.revision,
    ).canonical_fingerprint()


def admin_user_profile_payload_fingerprint(
    profile: AdminUserProfilePayloadSource,
) -> Fingerprint:
    """Fingerprint only the bounded mutable profile supplied by an owner."""

    return _AdminUserProfilePayload(
        resource_kind=AdminConfigResourceKind.USER,
        operation=AdminConfigOperation.REPLACE_PROFILE,
        country=profile.country,
        roles=profile.roles,
        turnover=profile.turnover,
        total_deposit=profile.total_deposit,
    ).canonical_fingerprint()


def admin_promotion_create_payload_fingerprint(
    record: AdminPromotionCreatePayloadSource,
) -> Fingerprint:
    """Fingerprint the exact normalized promotion payload written by storage."""

    return _AdminPromotionCreatePayload(
        resource_kind=AdminConfigResourceKind.PROMOTION,
        operation=AdminConfigOperation.CREATE,
        tenant_id=record.tenant_id,
        promotion_id=record.promotion_id,
        eligible_countries=record.eligible_countries,
        presentations=tuple(
            _AdminPromotionPresentationPayload(
                language=item.language,
                name=item.name,
                description=item.description,
            )
            for item in record.presentations
        ),
        enabled=record.enabled,
        active_from=record.active_from,
        active_until=record.active_until,
        revision=record.revision,
    ).canonical_fingerprint()


def state_payload_fingerprint(*, operation: AdminConfigOperation, state: bool) -> Fingerprint:
    """Fingerprint one bounded state transition without clocks or provider material."""

    return fingerprint_text(
        f"admin-config-state\x1f{operation.value}\x1f{str(state).lower()}"
    )


def resource_allows_operation(
    resource_kind: AdminConfigResourceKind,
    operation: AdminConfigOperation,
) -> bool:
    allowed = {
        AdminConfigResourceKind.USER: frozenset(
            (
                AdminConfigOperation.CREATE,
                AdminConfigOperation.REPLACE_PROFILE,
                AdminConfigOperation.SET_ACTIVE,
            )
        ),
        AdminConfigResourceKind.PROMOTION: frozenset(
            (AdminConfigOperation.CREATE, AdminConfigOperation.SET_ENABLED)
        ),
        AdminConfigResourceKind.BONUS: frozenset(
            (AdminConfigOperation.CREATE, AdminConfigOperation.SET_ACTIVE)
        ),
    }
    return operation in allowed[resource_kind]


def role_allows_admin_config_mutation(role: AdminConfigRole) -> bool:
    return role == AdminConfigRole.OWNER


class AdminConfigPrincipal(ContractModel):
    """Server-authenticated authority; no mutation body can construct this."""

    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    actor_id: OpaqueId
    role: AdminConfigRole
    authenticator_ref: VersionedRef
    authenticated_at: UtcDateTime

    @model_validator(mode="after")
    def validate_authenticator(self) -> AdminConfigPrincipal:
        if self.authenticator_ref.kind != "authenticator":
            raise ValueError("admin config principal requires an authenticator")
        return self


class AdminConfigTargetRef(ContractModel):
    schema_version: SchemaVersion = "1.0"
    tenant_id: OpaqueId
    resource_kind: AdminConfigResourceKind
    resource_id: OpaqueId


class AdminConfigArtifactRef(ContractModel):
    schema_version: SchemaVersion = "1.0"
    artifact_id: OpaqueId
    artifact_kind: AdminConfigArtifactKind
    tenant_id: OpaqueId
    fingerprint: Fingerprint


class AdminConfigProposal(ContractModel):
    schema_version: SchemaVersion = "1.0"
    proposal_id: OpaqueId
    tenant_id: OpaqueId
    actor_id: OpaqueId
    actor_role: AdminConfigRole
    authenticator_ref: VersionedRef
    authenticated_at: UtcDateTime
    operation: AdminConfigOperation
    target: AdminConfigTargetRef
    expected_revision: Annotated[int, Field(ge=0)]
    desired_state: bool | None = None
    payload_fingerprint: Fingerprint
    idempotency_key: OpaqueId
    reason_code: ReasonCode
    requested_at: UtcDateTime

    @model_validator(mode="after")
    def validate_proposal(self) -> AdminConfigProposal:
        _validate_target_operation(
            tenant_id=self.tenant_id,
            target=self.target,
            operation=self.operation,
            expected_revision=self.expected_revision,
            desired_state=self.desired_state,
        )
        if self.authenticator_ref.kind != "authenticator":
            raise ValueError("admin config proposal requires its server authenticator")
        if self.authenticated_at > self.requested_at:
            raise ValueError("admin config proposal predates authentication")
        if self.proposal_id != expected_admin_config_proposal_id(
            tenant_id=self.tenant_id,
            actor_id=self.actor_id,
            actor_role=self.actor_role,
            authenticator_ref=self.authenticator_ref,
            operation=self.operation,
            target=self.target,
            expected_revision=self.expected_revision,
            desired_state=self.desired_state,
            payload_fingerprint=self.payload_fingerprint,
            idempotency_key=self.idempotency_key,
        ):
            raise ValueError("admin config proposal id is not deterministic")
        return self

    def to_ref(self) -> AdminConfigArtifactRef:
        return AdminConfigArtifactRef(
            artifact_id=self.proposal_id,
            artifact_kind="admin_config_proposal",
            tenant_id=self.tenant_id,
            fingerprint=self.semantic_fingerprint(),
        )

    def semantic_fingerprint(self) -> Fingerprint:
        return admin_config_proposal_semantic_fingerprint(
            tenant_id=self.tenant_id,
            actor_id=self.actor_id,
            actor_role=self.actor_role,
            authenticator_ref=self.authenticator_ref,
            operation=self.operation,
            target=self.target,
            expected_revision=self.expected_revision,
            desired_state=self.desired_state,
            payload_fingerprint=self.payload_fingerprint,
            idempotency_key=self.idempotency_key,
        )


class AdminConfigAuthorizationRecord(ContractModel):
    schema_version: SchemaVersion = "1.0"
    authorization_id: OpaqueId
    tenant_id: OpaqueId
    proposal_ref: AdminConfigArtifactRef
    operation: AdminConfigOperation
    target: AdminConfigTargetRef
    actor_id: OpaqueId
    checked_role: AdminConfigRole
    decision: AuthorizationDecision
    policy_ref: VersionedRef
    reason_code: ReasonCode
    checked_at: UtcDateTime
    valid_until: UtcDateTime

    @model_validator(mode="after")
    def validate_authorization(self) -> AdminConfigAuthorizationRecord:
        if self.proposal_ref.artifact_kind != "admin_config_proposal":
            raise ValueError("admin config authorization must reference a proposal")
        if self.proposal_ref.tenant_id != self.tenant_id:
            raise ValueError("admin config authorization crossed tenant scope")
        if self.target.tenant_id != self.tenant_id:
            raise ValueError("admin config authorization target crossed tenant scope")
        if self.policy_ref.kind != "admin-config-policy":
            raise ValueError("admin config authorization requires its bounded policy")
        if self.valid_until <= self.checked_at:
            raise ValueError("admin config authorization must expire after it is checked")
        allowed = role_allows_admin_config_mutation(self.checked_role)
        if (self.decision == AuthorizationDecision.ALLOWED) != allowed:
            raise ValueError("admin config authorization contradicts the checked role")
        if self.authorization_id != expected_admin_config_authorization_id(
            tenant_id=self.tenant_id,
            proposal_ref=self.proposal_ref,
            policy_ref=self.policy_ref,
        ):
            raise ValueError("admin config authorization id is not deterministic")
        return self

    def to_ref(self) -> AdminConfigArtifactRef:
        return AdminConfigArtifactRef(
            artifact_id=self.authorization_id,
            artifact_kind="admin_config_authorization",
            tenant_id=self.tenant_id,
            fingerprint=self.semantic_fingerprint(),
        )

    def semantic_fingerprint(self) -> Fingerprint:
        return fingerprint_text(
            "\x1f".join(
                (
                    self.tenant_id,
                    self.proposal_ref.canonical_fingerprint(),
                    self.operation.value,
                    self.target.canonical_fingerprint(),
                    self.actor_id,
                    self.checked_role.value,
                    self.decision.value,
                    self.policy_ref.canonical_fingerprint(),
                    self.reason_code,
                )
            )
        )


class AdminConfigCommand(ContractModel):
    schema_version: SchemaVersion = "1.0"
    command_id: OpaqueId
    tenant_id: OpaqueId
    operation: AdminConfigOperation
    target: AdminConfigTargetRef
    expected_revision: Annotated[int, Field(ge=0)]
    desired_state: bool | None = None
    payload_fingerprint: Fingerprint
    proposal_ref: AdminConfigArtifactRef
    authorization_ref: AdminConfigArtifactRef
    idempotency_key: OpaqueId
    deadline_at: UtcDateTime

    @model_validator(mode="after")
    def validate_command(self) -> AdminConfigCommand:
        _validate_target_operation(
            tenant_id=self.tenant_id,
            target=self.target,
            operation=self.operation,
            expected_revision=self.expected_revision,
            desired_state=self.desired_state,
        )
        if self.proposal_ref.artifact_kind != "admin_config_proposal":
            raise ValueError("admin config command requires its proposal")
        if self.authorization_ref.artifact_kind != "admin_config_authorization":
            raise ValueError("admin config command requires its authorization")
        if any(
            ref.tenant_id != self.tenant_id
            for ref in (self.proposal_ref, self.authorization_ref)
        ):
            raise ValueError("admin config command crossed tenant scope")
        if self.command_id != expected_admin_config_command_id(
            tenant_id=self.tenant_id,
            proposal_ref=self.proposal_ref,
            authorization_ref=self.authorization_ref,
        ):
            raise ValueError("admin config command id is not deterministic")
        return self

    def to_ref(self) -> AdminConfigArtifactRef:
        return AdminConfigArtifactRef(
            artifact_id=self.command_id,
            artifact_kind="admin_config_command",
            tenant_id=self.tenant_id,
            fingerprint=self.semantic_fingerprint(),
        )

    def semantic_fingerprint(self) -> Fingerprint:
        return fingerprint_text(
            "\x1f".join(
                (
                    self.tenant_id,
                    self.operation.value,
                    self.target.canonical_fingerprint(),
                    str(self.expected_revision),
                    _state_text(self.desired_state),
                    self.payload_fingerprint,
                    self.proposal_ref.canonical_fingerprint(),
                    self.authorization_ref.canonical_fingerprint(),
                    self.idempotency_key,
                )
            )
        )


class AdminConfigExecution(ContractModel):
    schema_version: SchemaVersion = "1.0"
    proposal: AdminConfigProposal
    authorization: AdminConfigAuthorizationRecord
    command: AdminConfigCommand

    @model_validator(mode="after")
    def validate_chain(self) -> AdminConfigExecution:
        if self.authorization.decision != AuthorizationDecision.ALLOWED:
            raise ValueError("denied admin config authorization cannot produce a command")
        if self.authorization.proposal_ref != self.proposal.to_ref():
            raise ValueError("admin config authorization does not match its proposal")
        if self.command.proposal_ref != self.proposal.to_ref():
            raise ValueError("admin config command does not match its proposal")
        if self.command.authorization_ref != self.authorization.to_ref():
            raise ValueError("admin config command does not match its authorization")
        if any(
            value != self.proposal.tenant_id
            for value in (self.authorization.tenant_id, self.command.tenant_id)
        ):
            raise ValueError("admin config execution crossed tenant scope")
        if self.authorization.actor_id != self.proposal.actor_id:
            raise ValueError("admin config authorization changed the actor")
        if self.authorization.checked_role != self.proposal.actor_role:
            raise ValueError("admin config authorization changed the role")
        if self.authorization.checked_at < self.proposal.requested_at:
            raise ValueError("admin config authorization predates its proposal")
        if any(
            value != self.proposal.operation
            for value in (self.authorization.operation, self.command.operation)
        ):
            raise ValueError("admin config execution changed operation")
        if any(
            value != self.proposal.target
            for value in (self.authorization.target, self.command.target)
        ):
            raise ValueError("admin config execution changed target")
        if self.command.expected_revision != self.proposal.expected_revision:
            raise ValueError("admin config execution changed expected revision")
        if self.command.desired_state != self.proposal.desired_state:
            raise ValueError("admin config execution changed desired state")
        if self.command.payload_fingerprint != self.proposal.payload_fingerprint:
            raise ValueError("admin config execution changed payload fingerprint")
        if self.command.idempotency_key != self.proposal.idempotency_key:
            raise ValueError("admin config execution changed idempotency key")
        if self.command.deadline_at > self.authorization.valid_until:
            raise ValueError("admin config command outlives its authorization")
        if self.command.deadline_at <= self.authorization.checked_at:
            raise ValueError("admin config command deadline is already expired")
        return self

    def semantic_fingerprint(self) -> Fingerprint:
        return fingerprint_text(
            "\x1f".join(
                (
                    self.proposal.to_ref().canonical_fingerprint(),
                    self.authorization.to_ref().canonical_fingerprint(),
                    self.command.to_ref().canonical_fingerprint(),
                )
            )
        )


class AdminConfigReceipt(ContractModel):
    schema_version: SchemaVersion = "1.0"
    receipt_id: OpaqueId
    tenant_id: OpaqueId
    command_ref: AdminConfigArtifactRef
    operation: AdminConfigOperation
    target: AdminConfigTargetRef
    idempotency_key: OpaqueId
    status: ReceiptStatus
    before_revision: Annotated[int, Field(ge=0)]
    after_revision: Annotated[int, Field(ge=0)]
    result_fingerprint: Fingerprint | None = None
    result_code: ReasonCode
    completed_at: UtcDateTime

    @model_validator(mode="after")
    def validate_receipt(self) -> AdminConfigReceipt:
        if self.command_ref.artifact_kind != "admin_config_command":
            raise ValueError("admin config receipt must reference a command")
        if self.command_ref.tenant_id != self.tenant_id:
            raise ValueError("admin config receipt crossed tenant scope")
        if self.target.tenant_id != self.tenant_id:
            raise ValueError("admin config receipt target crossed tenant scope")
        if self.status == ReceiptStatus.COMPLETED:
            if self.after_revision != self.before_revision + 1:
                raise ValueError("completed admin config receipt must advance one revision")
            if self.result_fingerprint is None:
                raise ValueError("completed admin config receipt requires a result fingerprint")
        else:
            if self.after_revision != self.before_revision:
                raise ValueError("non-completed admin config receipt cannot attest a change")
            if self.result_fingerprint is not None:
                raise ValueError("non-completed admin config receipt cannot attest a result")
        if self.receipt_id != expected_admin_config_receipt_id(
            tenant_id=self.tenant_id,
            command_ref=self.command_ref,
        ):
            raise ValueError("admin config receipt id is not deterministic")
        return self


def expected_admin_config_proposal_id(
    *,
    tenant_id: str,
    actor_id: str,
    actor_role: AdminConfigRole,
    authenticator_ref: VersionedRef,
    operation: AdminConfigOperation,
    target: AdminConfigTargetRef,
    expected_revision: int,
    desired_state: bool | None,
    payload_fingerprint: Fingerprint,
    idempotency_key: str,
) -> str:
    return "admin-config-proposal-" + admin_config_proposal_semantic_fingerprint(
        tenant_id=tenant_id,
        actor_id=actor_id,
        actor_role=actor_role,
        authenticator_ref=authenticator_ref,
        operation=operation,
        target=target,
        expected_revision=expected_revision,
        desired_state=desired_state,
        payload_fingerprint=payload_fingerprint,
        idempotency_key=idempotency_key,
    )[:32]


def admin_config_proposal_semantic_fingerprint(
    *,
    tenant_id: str,
    actor_id: str,
    actor_role: AdminConfigRole,
    authenticator_ref: VersionedRef,
    operation: AdminConfigOperation,
    target: AdminConfigTargetRef,
    expected_revision: int,
    desired_state: bool | None,
    payload_fingerprint: Fingerprint,
    idempotency_key: str,
) -> Fingerprint:
    return fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                actor_id,
                actor_role.value,
                authenticator_ref.canonical_fingerprint(),
                operation.value,
                target.canonical_fingerprint(),
                str(expected_revision),
                _state_text(desired_state),
                payload_fingerprint,
                idempotency_key,
            )
        )
    )


def expected_admin_config_authorization_id(
    *,
    tenant_id: str,
    proposal_ref: AdminConfigArtifactRef,
    policy_ref: VersionedRef,
) -> str:
    return "admin-config-authorization-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                proposal_ref.canonical_fingerprint(),
                policy_ref.canonical_fingerprint(),
            )
        )
    )[:32]


def expected_admin_config_command_id(
    *,
    tenant_id: str,
    proposal_ref: AdminConfigArtifactRef,
    authorization_ref: AdminConfigArtifactRef,
) -> str:
    return "admin-config-command-" + fingerprint_text(
        "\x1f".join(
            (
                tenant_id,
                proposal_ref.canonical_fingerprint(),
                authorization_ref.canonical_fingerprint(),
            )
        )
    )[:32]


def expected_admin_config_receipt_id(
    *,
    tenant_id: str,
    command_ref: AdminConfigArtifactRef,
) -> str:
    return "admin-config-receipt-" + fingerprint_text(
        "\x1f".join((tenant_id, command_ref.canonical_fingerprint()))
    )[:32]


def _validate_target_operation(
    *,
    tenant_id: str,
    target: AdminConfigTargetRef,
    operation: AdminConfigOperation,
    expected_revision: int,
    desired_state: bool | None,
) -> None:
    if target.tenant_id != tenant_id:
        raise ValueError("admin config target crossed tenant scope")
    if not resource_allows_operation(target.resource_kind, operation):
        raise ValueError("admin config operation is not allowed for this resource")
    if operation == AdminConfigOperation.CREATE:
        if expected_revision != 0 or desired_state is not None:
            raise ValueError("admin config create must target absent revision zero")
    elif operation == AdminConfigOperation.REPLACE_PROFILE:
        if expected_revision < 1 or desired_state is not None:
            raise ValueError(
                "admin config profile replacement requires a revision and no boolean state"
            )
    elif expected_revision < 1 or type(desired_state) is not bool:
        raise ValueError("admin config state change requires revision and boolean state")


def _state_text(value: bool | None) -> str:
    if value is None:
        return "none"
    return "true" if value else "false"
