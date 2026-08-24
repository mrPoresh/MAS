from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import TypeAdapter, ValidationError

from intent_platform.domain.admin_config_mutations import (
    AdminConfigAuthorizationRecord,
    AdminConfigCommand,
    AdminConfigExecution,
    AdminConfigOperation,
    AdminConfigPrincipal,
    AdminConfigProposal,
    AdminConfigReceipt,
    AdminConfigTargetRef,
    expected_admin_config_authorization_id,
    expected_admin_config_command_id,
    expected_admin_config_proposal_id,
    role_allows_admin_config_mutation,
)
from intent_platform.domain.admin_config_mutations import (
    state_payload_fingerprint as state_payload_fingerprint,
)
from intent_platform.domain.base import Fingerprint, VersionedRef, fingerprint_text
from intent_platform.domain.enums import AuthorizationDecision

ADMIN_CONFIG_POLICY_REF = VersionedRef(
    kind="admin-config-policy",
    definition_id="owner-only",
    version="1.0.0",
    fingerprint=fingerprint_text("admin-config-policy:owner-only:1.0.0"),
)
_UTC_DATETIME = TypeAdapter(datetime)


class AdminConfigMutationError(RuntimeError):
    """Safe base error for bounded admin configuration mutations."""


class AdminConfigMutationRejected(AdminConfigMutationError):
    """Strict mutation input or authenticated context was rejected."""


class AdminConfigMutationForbidden(AdminConfigMutationError):
    """The authenticated admin role cannot mutate configuration."""

    def __init__(
        self,
        message: str,
        *,
        proposal: AdminConfigProposal,
        authorization: AdminConfigAuthorizationRecord,
    ) -> None:
        super().__init__(message)
        self.proposal = proposal
        self.authorization = authorization


class AdminConfigMutationConflict(AdminConfigMutationError):
    """Idempotency or concurrent state conflicts with this request."""


class AdminConfigMutationUnavailable(AdminConfigMutationError):
    """The durable mutation boundary cannot safely answer."""


def build_admin_config_execution(
    *,
    principal: AdminConfigPrincipal,
    operation: AdminConfigOperation,
    target: AdminConfigTargetRef,
    expected_revision: int,
    desired_state: bool | None,
    payload_fingerprint: Fingerprint,
    idempotency_key: str,
    now: datetime,
) -> AdminConfigExecution:
    if not isinstance(principal, AdminConfigPrincipal):
        raise AdminConfigMutationRejected("mutation requires an authenticated principal")
    try:
        requested_at = _UTC_DATETIME.validate_python(now, strict=True)
        if requested_at.tzinfo is None or requested_at.utcoffset() is None:
            raise ValueError("clock must be timezone-aware")
        requested_at = requested_at.astimezone(UTC)
        if requested_at < principal.authenticated_at:
            raise ValueError("mutation cannot predate authentication")
        proposal = AdminConfigProposal(
            proposal_id=expected_admin_config_proposal_id(
                tenant_id=principal.tenant_id,
                actor_id=principal.actor_id,
                actor_role=principal.role,
                authenticator_ref=principal.authenticator_ref,
                operation=operation,
                target=target,
                expected_revision=expected_revision,
                desired_state=desired_state,
                payload_fingerprint=payload_fingerprint,
                idempotency_key=idempotency_key,
            ),
            tenant_id=principal.tenant_id,
            actor_id=principal.actor_id,
            actor_role=principal.role,
            authenticator_ref=principal.authenticator_ref,
            authenticated_at=principal.authenticated_at,
            operation=operation,
            target=target,
            expected_revision=expected_revision,
            desired_state=desired_state,
            payload_fingerprint=payload_fingerprint,
            idempotency_key=idempotency_key,
            reason_code=f"admin_config_{operation.value}_requested",
            requested_at=requested_at,
        )
        allowed = role_allows_admin_config_mutation(principal.role)
        decision = (
            AuthorizationDecision.ALLOWED if allowed else AuthorizationDecision.DENIED
        )
        authorization = AdminConfigAuthorizationRecord(
            authorization_id=expected_admin_config_authorization_id(
                tenant_id=principal.tenant_id,
                proposal_ref=proposal.to_ref(),
                policy_ref=ADMIN_CONFIG_POLICY_REF,
            ),
            tenant_id=principal.tenant_id,
            proposal_ref=proposal.to_ref(),
            operation=operation,
            target=target,
            actor_id=principal.actor_id,
            checked_role=principal.role,
            decision=decision,
            policy_ref=ADMIN_CONFIG_POLICY_REF,
            reason_code=(
                "admin_config_owner_authorized"
                if allowed
                else "admin_config_owner_role_required"
            ),
            checked_at=requested_at,
            valid_until=requested_at + timedelta(seconds=30),
        )
        if not allowed:
            raise AdminConfigMutationForbidden(
                "owner role is required for admin configuration mutations",
                proposal=proposal,
                authorization=authorization,
            )
        command = AdminConfigCommand(
            command_id=expected_admin_config_command_id(
                tenant_id=principal.tenant_id,
                proposal_ref=proposal.to_ref(),
                authorization_ref=authorization.to_ref(),
            ),
            tenant_id=principal.tenant_id,
            operation=operation,
            target=target,
            expected_revision=expected_revision,
            desired_state=desired_state,
            payload_fingerprint=payload_fingerprint,
            proposal_ref=proposal.to_ref(),
            authorization_ref=authorization.to_ref(),
            idempotency_key=idempotency_key,
            deadline_at=requested_at + timedelta(seconds=30),
        )
        return AdminConfigExecution(
            proposal=proposal,
            authorization=authorization,
            command=command,
        )
    except AdminConfigMutationForbidden:
        raise
    except (TypeError, ValueError, ValidationError) as exc:
        raise AdminConfigMutationRejected("admin config mutation was rejected") from exc


def validate_admin_config_receipt(
    execution: AdminConfigExecution,
    receipt: AdminConfigReceipt,
) -> None:
    if not isinstance(receipt, AdminConfigReceipt):
        raise AdminConfigMutationUnavailable("mutation store returned a non-receipt")
    if (
        receipt.tenant_id != execution.command.tenant_id
        or receipt.command_ref != execution.command.to_ref()
        or receipt.operation != execution.command.operation
        or receipt.target != execution.command.target
        or receipt.idempotency_key != execution.command.idempotency_key
    ):
        raise AdminConfigMutationUnavailable("mutation receipt contradicts its command")
