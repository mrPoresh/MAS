from __future__ import annotations

from intent_platform.application.action_commit import ActionCommitGate, ActivationPort
from intent_platform.application.action_pipeline import ActionPipeline
from intent_platform.application.action_proposer import ActionProposer
from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    default_action_policy_catalog,
)
from intent_platform.application.policy_engine import (
    DenyByDefaultPolicyEngine,
    StaticEmergencyDeny,
)

# No published live emergency source exists yet. Policy and commit composition
# share this one epoch until a tenant-scoped source replaces it.
EMERGENCY_DENY_EPOCH = 0


def build_default_action_pipeline(
    *,
    tenant_id: str,
    activation: ActivationPort,
) -> ActionPipeline:
    """Build the shared product proposal, policy, and commit-boundary path.

    Live calls ``run`` and may reach the injected commit boundary. Simulator
    calls only ``preview`` and therefore shares the catalog and authorization
    semantics without reading activation state or preparing a command.
    """

    catalog = default_action_policy_catalog(tenant_id)
    return ActionPipeline(
        proposer=ActionProposer(catalog=catalog),
        engine=DenyByDefaultPolicyEngine(
            deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
            catalog=catalog,
            emergency=StaticEmergencyDeny(),
        ),
        gate=ActionCommitGate(activation=activation),
    )
