from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Protocol

from pydantic import Field, model_validator

from intent_platform.domain.base import (
    ArtifactMeta,
    ContractModel,
    OpaqueId,
    ReasonCode,
    TenantScope,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    ActionProposal,
    ApprovalRecord,
    ApproverPrincipal,
    AuthorizationRecord,
    arguments_match_fence,
)
from intent_platform.domain.enums import (
    ActionName,
    ApprovalStatus,
    AuthorizationDecision,
    RiskLevel,
)
from intent_platform.domain.policies import ActionPolicy, ActionPolicyCatalog


class PolicyEngineError(RuntimeError):
    """The engine could not reach a decision, so no authorization may be recorded."""


class EmergencyDenyState(ContractModel):
    """Tenant-scoped revocation switch; its epoch fences already-issued authorizations."""

    tenant_id: OpaqueId
    epoch: Annotated[int, Field(ge=0)]
    denied_actions: Annotated[tuple[ActionName, ...], Field(max_length=len(ActionName))] = ()
    denies_all_actions: bool = False

    @model_validator(mode="after")
    def validate_state(self) -> EmergencyDenyState:
        if len(self.denied_actions) != len(set(self.denied_actions)):
            raise ValueError("emergency deny cannot repeat an action")
        if self.denies_all_actions and self.denied_actions:
            raise ValueError("a total emergency deny cannot also enumerate actions")
        if (self.denies_all_actions or self.denied_actions) and self.epoch == 0:
            raise ValueError("an active emergency deny must advance the epoch")
        return self

    def denies(self, action: ActionName) -> bool:
        return self.denies_all_actions or action in self.denied_actions


class EmergencyDenyPort(Protocol):
    def current(self, *, tenant_id: str) -> EmergencyDenyState: ...


class StaticEmergencyDeny:
    """Process-local revocation switch used by tests and local demos."""

    def __init__(self, *states: EmergencyDenyState) -> None:
        by_tenant: dict[str, EmergencyDenyState] = {}
        for state in states:
            if state.tenant_id in by_tenant:
                raise ValueError("emergency deny cannot repeat a tenant")
            by_tenant[state.tenant_id] = state
        self._states = by_tenant

    def current(self, *, tenant_id: str) -> EmergencyDenyState:
        state = self._states.get(tenant_id)
        if state is None:
            return EmergencyDenyState(tenant_id=tenant_id, epoch=0)
        return state


class DenyByDefaultPolicyEngine:
    """Server-side authority that turns a proposal into an AuthorizationRecord.

    Every proposal is denied unless a pinned policy grants exactly this tenant,
    intent, action, risk, and revision fence. The engine never reads model output:
    it re-derives every fact from the run context and the pinned catalog, so a
    proposal is only ever the *subject* of a decision, never a source of authority.
    """

    def __init__(
        self,
        *,
        deny_by_default_ref: VersionedRef,
        catalog: ActionPolicyCatalog,
        emergency: EmergencyDenyPort,
    ) -> None:
        if deny_by_default_ref.kind != "policy":
            raise ValueError("deny-by-default reference must be a policy ref")
        self._deny_by_default_ref = deny_by_default_ref
        self._catalog = catalog
        self._emergency = emergency

    def authorize(
        self,
        context: RunContext,
        proposal: ActionProposal,
        *,
        now: datetime,
        approval: ApprovalRecord | None = None,
        approver_principal: ApproverPrincipal | None = None,
    ) -> AuthorizationRecord:
        if now.tzinfo is None or now.utcoffset() is None:
            raise PolicyEngineError("policy engine clock must be timezone-aware")
        emergency = self._emergency.current(tenant_id=context.tenant_id)
        if emergency.tenant_id != context.tenant_id:
            raise PolicyEngineError("emergency deny state crossed tenant scope")

        def deny(
            reason_code: ReasonCode,
            *,
            risk_level: RiskLevel = RiskLevel.PROHIBITED,
            policy: ActionPolicy | None = None,
            decision: AuthorizationDecision = AuthorizationDecision.DENIED,
        ) -> AuthorizationRecord:
            return self._record(
                context,
                proposal,
                now=now,
                decision=decision,
                reason_code=reason_code,
                risk_level=risk_level,
                policy=policy,
                emergency_epoch=emergency.epoch,
            )

        scope_denial = self._scope_reason(context, proposal)
        if scope_denial is not None:
            return deny(scope_denial)

        policy = self._catalog.policy_for(proposal.action)
        if policy is None:
            return deny("action_has_no_pinned_policy")

        pinning_denial = self._pinning_reason(context, proposal, policy)
        if pinning_denial is not None:
            return deny(pinning_denial, policy=policy)

        if policy.risk_level == RiskLevel.PROHIBITED:
            return deny("action_is_prohibited", policy=policy)
        if proposal.risk_level != policy.risk_level:
            return deny("proposal_risk_does_not_match_policy", policy=policy)

        # From here the policy owns the risk level, so denials carry it verbatim.
        if not policy.grants_action(
            tenant_id=context.tenant_id,
            intent_id=proposal.intent_id,
        ):
            return deny(
                "tenant_intent_has_no_action_grant",
                risk_level=policy.risk_level,
                policy=policy,
            )

        fence_denial = self._fence_reason(context, proposal)
        if fence_denial is not None:
            return deny(fence_denial, risk_level=policy.risk_level, policy=policy)

        if context.deadline_at <= now:
            return deny("run_deadline_expired", risk_level=policy.risk_level, policy=policy)

        if emergency.denies(proposal.action):
            return deny(
                "emergency_deny_is_active",
                risk_level=policy.risk_level,
                policy=policy,
                decision=AuthorizationDecision.REVOKED,
            )

        reason_codes: tuple[ReasonCode, ...] = ("policy_grant_matched",)
        if policy.risk_level == RiskLevel.HIGH:
            approval_denial = self._approval_reason(
                context,
                policy,
                approval=approval,
                approver_principal=approver_principal,
                now=now,
            )
            if approval_denial is not None:
                decision, reason_code = approval_denial
                return deny(
                    reason_code,
                    risk_level=policy.risk_level,
                    policy=policy,
                    decision=decision,
                )
            reason_codes += ("human_approval_verified",)

        return self._record(
            context,
            proposal,
            now=now,
            decision=AuthorizationDecision.ALLOWED,
            reason_code=reason_codes,
            risk_level=policy.risk_level,
            policy=policy,
            emergency_epoch=emergency.epoch,
            valid_until=min(
                now + timedelta(seconds=policy.authorization_ttl_seconds),
                context.deadline_at,
            ),
        )

    def _scope_reason(
        self,
        context: RunContext,
        proposal: ActionProposal,
    ) -> ReasonCode | None:
        if (
            proposal.meta.tenant_id != context.tenant_id
            or proposal.meta.run_id != context.run_id
        ):
            return "proposal_is_outside_the_run_scope"
        if any(
            evidence_ref.artifact_kind != "evidence_item"
            or evidence_ref.tenant_id != context.tenant_id
            or evidence_ref.run_id != context.run_id
            for evidence_ref in proposal.evidence_refs
        ):
            return "proposal_evidence_is_outside_the_run_scope"
        if (
            proposal.verification_ref.tenant_id != context.tenant_id
            or proposal.verification_ref.run_id != context.run_id
        ):
            return "proposal_verification_is_outside_the_run_scope"
        return None

    def _pinning_reason(
        self,
        context: RunContext,
        proposal: ActionProposal,
        policy: ActionPolicy,
    ) -> ReasonCode | None:
        lock = context.dependency_lock
        if self._deny_by_default_ref not in lock.policies:
            return "deny_by_default_policy_is_not_pinned"
        if policy.policy_ref not in lock.policies:
            return "action_policy_is_not_pinned"
        if policy.action_ref != proposal.action_ref:
            return "proposal_action_ref_does_not_match_policy"
        if proposal.action_ref not in lock.actions:
            return "action_is_not_pinned"
        if not any(
            binding.action == proposal.action and binding.action_ref == proposal.action_ref
            for binding in lock.action_bindings
        ):
            return "action_has_no_pinned_executor_binding"
        return None

    def _fence_reason(
        self,
        context: RunContext,
        proposal: ActionProposal,
    ) -> ReasonCode | None:
        fence = proposal.revision_fence
        if fence.tenant_id != context.tenant_id:
            return "fence_tenant_mismatch"
        if fence.conversation_id != context.conversation_id:
            return "fence_conversation_mismatch"
        if fence.subject_id != context.subject_id:
            return "fence_subject_mismatch"
        if fence.expected_conversation_revision != context.conversation_revision:
            return "conversation_revision_is_stale"
        if fence.expected_subject_revision != context.subject_revision:
            return "subject_revision_is_stale"
        if not arguments_match_fence(proposal.action, proposal.arguments, fence):
            return "arguments_do_not_match_the_fence"
        return None

    def _approval_reason(
        self,
        context: RunContext,
        policy: ActionPolicy,
        *,
        approval: ApprovalRecord | None,
        approver_principal: ApproverPrincipal | None,
        now: datetime,
    ) -> tuple[AuthorizationDecision, ReasonCode] | None:
        denied = AuthorizationDecision.DENIED
        if any(
            role not in context.dependency_lock.approval_roles
            for role in policy.approval_roles
        ):
            return denied, "approval_role_is_not_pinned_by_the_dependency_lock"
        if approval is None or approver_principal is None:
            return (
                AuthorizationDecision.APPROVAL_REQUIRED,
                "high_risk_requires_human_approval",
            )
        if approver_principal.tenant_id != context.tenant_id:
            return denied, "approver_principal_tenant_mismatch"
        if approver_principal.authenticator_ref not in context.dependency_lock.authenticators:
            return denied, "approver_authenticator_is_not_pinned"
        if approver_principal.authenticated_at > now:
            return denied, "approver_authentication_time_is_in_the_future"
        if approval.status != ApprovalStatus.APPROVED:
            return denied, "approval_is_not_approved"
        if approval.decided_at is None or approval.decided_at > now:
            return denied, "approval_decision_time_is_in_the_future"
        if approval.expires_at < now:
            return denied, "approval_expired"
        if approval.approver_id != approver_principal.principal_id:
            return denied, "approval_does_not_match_the_authenticated_principal"
        role = approval.approver_role
        if role is None or role not in approver_principal.roles:
            return denied, "approval_role_is_not_held_by_the_authenticated_principal"
        if role not in policy.approval_roles:
            return denied, "approval_role_is_not_allowed_by_the_action_policy"
        return None

    def _record(
        self,
        context: RunContext,
        proposal: ActionProposal,
        *,
        now: datetime,
        decision: AuthorizationDecision,
        reason_code: ReasonCode | tuple[ReasonCode, ...],
        risk_level: RiskLevel,
        policy: ActionPolicy | None,
        emergency_epoch: int,
        valid_until: datetime | None = None,
    ) -> AuthorizationRecord:
        policy_refs: tuple[VersionedRef, ...] = (self._deny_by_default_ref,)
        if policy is not None:
            policy_refs += (policy.policy_ref,)
        authorization_id = "authorization-" + fingerprint_text(
            "\x1f".join(
                (
                    context.tenant_id,
                    context.run_id,
                    proposal.proposal_id,
                    proposal.canonical_fingerprint(),
                )
            )
        )
        return AuthorizationRecord(
            meta=ArtifactMeta(
                artifact_id=authorization_id,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                created_at=now,
            ),
            authorization_id=authorization_id,
            proposal_ref=proposal.to_ref(),
            proposal_fingerprint=proposal.canonical_fingerprint(),
            decision=decision,
            policy_refs=policy_refs,
            checked_scope=TenantScope(tenant_id=context.tenant_id),
            checked_subject_id=context.subject_id,
            checked_revision_fence=proposal.revision_fence,
            risk_level=risk_level,
            reason_codes=(
                (reason_code,) if isinstance(reason_code, str) else reason_code
            ),
            valid_until=valid_until if valid_until is not None else now,
            emergency_deny_epoch=emergency_epoch,
        )
