from __future__ import annotations

from typing import Annotated

from pydantic import Field, model_validator

from .base import ContractModel, OpaqueId, VersionedRef
from .enums import ActionName, IntentId, RiskLevel

RISK_RANK: dict[RiskLevel, int] = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.PROHIBITED: 3,
}


class ActionGrant(ContractModel):
    """Tenant-scoped allowlist of the intents that may reach one published action."""

    tenant_id: OpaqueId
    intent_ids: Annotated[
        tuple[IntentId, ...],
        Field(min_length=1, max_length=len(IntentId)),
    ]

    @model_validator(mode="after")
    def validate_grant(self) -> ActionGrant:
        if len(self.intent_ids) != len(set(self.intent_ids)):
            raise ValueError("action grant cannot repeat an intent")
        if IntentId.UNKNOWN in self.intent_ids:
            raise ValueError("an unknown intent can never be granted an action")
        return self


class ActionPolicy(ContractModel):
    """Deny-by-default authorization contract for exactly one published action.

    The policy — not the proposal, and never the model — is the authority on an
    action's risk level and on which roles may approve it.
    """

    policy_ref: VersionedRef
    action: ActionName
    action_ref: VersionedRef
    risk_level: RiskLevel
    grants: Annotated[tuple[ActionGrant, ...], Field(min_length=1, max_length=64)]
    approval_roles: Annotated[tuple[OpaqueId, ...], Field(max_length=16)] = ()
    authorization_ttl_seconds: Annotated[int, Field(ge=1, le=300)] = 60

    @model_validator(mode="after")
    def validate_policy(self) -> ActionPolicy:
        if self.policy_ref.kind != "policy":
            raise ValueError("action policy must reference a policy")
        if self.action_ref.kind != "action":
            raise ValueError("action policy must pin a published action")
        grant_keys = [
            (grant.tenant_id, intent_id)
            for grant in self.grants
            for intent_id in grant.intent_ids
        ]
        if len(grant_keys) != len(set(grant_keys)):
            raise ValueError("action policy contains duplicate tenant-intent grants")
        if len(self.approval_roles) != len(set(self.approval_roles)):
            raise ValueError("action policy cannot repeat an approval role")
        if (self.risk_level == RiskLevel.HIGH) != bool(self.approval_roles):
            raise ValueError("approval roles are required exactly for high-risk actions")
        return self

    def grants_action(self, *, tenant_id: str, intent_id: IntentId) -> bool:
        return any(
            grant.tenant_id == tenant_id and intent_id in grant.intent_ids
            for grant in self.grants
        )


class ActionPolicyCatalog(ContractModel):
    """The complete set of pinned action policies; anything absent is denied."""

    policies: Annotated[
        tuple[ActionPolicy, ...],
        Field(min_length=1, max_length=len(ActionName)),
    ]

    @model_validator(mode="after")
    def validate_catalog(self) -> ActionPolicyCatalog:
        actions = [policy.action for policy in self.policies]
        if len(actions) != len(set(actions)):
            raise ValueError("action policy catalog cannot repeat an action")
        policy_refs = [policy.policy_ref for policy in self.policies]
        if len(policy_refs) != len(set(policy_refs)):
            raise ValueError("action policy catalog cannot repeat a policy reference")
        action_refs = [policy.action_ref for policy in self.policies]
        if len(action_refs) != len(set(action_refs)):
            raise ValueError("action policy catalog cannot repeat an action reference")
        return self

    def policy_for(self, action: ActionName) -> ActionPolicy | None:
        return next(
            (policy for policy in self.policies if policy.action == action),
            None,
        )
