from __future__ import annotations

from intent_platform.application.clarification_handoff import (
    CLARIFICATION_HANDOFF_VERIFIER_REF,
    CLARIFICATION_STATE_EVIDENCE_SOURCE_REF,
)
from intent_platform.application.default_read_only_scenario import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MODEL_NAME,
    DEFAULT_POLICY_REF,
    DEFAULT_PROMPT_REF,
    DEFAULT_VERIFIER_REF,
    READ_TOOL_REFS,
    default_read_bindings,
    default_scenario,
    default_scenario_ref,
    model_profile_ref,
)
from intent_platform.application.read_planner import ScenarioRepository
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.context import ActionBindingLock, DependencyLock
from intent_platform.domain.enums import ActionName, IntentId, RiskLevel
from intent_platform.domain.policies import ActionGrant, ActionPolicy, ActionPolicyCatalog
from intent_platform.domain.scenarios import (
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
)


def _ref(kind: str, definition_id: str, material: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=fingerprint_text(material),
    )


DENY_BY_DEFAULT_POLICY_REF = _ref("policy", "deny-by-default-actions", "deny-by-default:v1")

REQUEST_BONUS_POLICY_REF = _ref("policy", "request-bonus", "request-bonus-policy:v1")
MARK_OPERATOR_REQUIRED_POLICY_REF = _ref(
    "policy", "mark-operator-required", "mark-operator-required-policy:v1"
)
STORE_REPLY_POLICY_REF = _ref("policy", "store-reply", "store-reply-policy:v1")

REQUEST_BONUS_ACTION_REF = _ref("action", "request-bonus", "request-bonus-action:v1")
MARK_OPERATOR_REQUIRED_ACTION_REF = _ref(
    "action", "mark-operator-required", "mark-operator-required-action:v1"
)
STORE_REPLY_ACTION_REF = _ref("action", "store-reply", "store-reply-action:v1")

OPERATOR_AUTHENTICATOR_REF = _ref(
    "authenticator", "operator-console", "operator-console-session:v1"
)

# No published action is high risk today, so no policy requires this role. The
# lock still pins it and its authenticator, because that is the vocabulary an
# approval must draw from the moment an action that moves value is published.
PAYOUT_OWNER_ROLE = "payout_owner"

_ACTION_REFS = {
    ActionName.REQUEST_BONUS: REQUEST_BONUS_ACTION_REF,
    ActionName.MARK_OPERATOR_REQUIRED: MARK_OPERATOR_REQUIRED_ACTION_REF,
    ActionName.STORE_REPLY: STORE_REPLY_ACTION_REF,
}

ACTIONABLE_INTENTS = tuple(intent for intent in IntentId if intent is not IntentId.UNKNOWN)


def action_scenario_ref(
    model_name: str = DEFAULT_MODEL_NAME,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
) -> VersionedRef:
    """Pin the acting scenario separately, so the read-only scenario stays read-only.

    The prompt is part of the material for the same reason it is in the
    read-only scenario: a scenario reference must not survive a change to what
    the scenario actually does.
    """

    profile = model_profile_ref(model_name, max_output_tokens)
    return _ref(
        "scenario",
        "default-acting-support",
        f"scenario:v1:acting:model-profile:{profile.fingerprint}"
        f":prompt:{DEFAULT_PROMPT_REF.fingerprint}",
    )


def default_action_policy_catalog(tenant_id: str) -> ActionPolicyCatalog:
    """Grant the narrowest tenant-intent pairs each published action can serve."""

    return ActionPolicyCatalog(
        policies=(
            # request_bonus does not award anything. It records that the subject
            # asked and is worth reviewing, which is the signal the back office
            # reacts to on its own. The human gate lives there, not in-band, so a
            # second in-band approval would only make the flow unreachable.
            ActionPolicy(
                policy_ref=REQUEST_BONUS_POLICY_REF,
                action=ActionName.REQUEST_BONUS,
                action_ref=REQUEST_BONUS_ACTION_REF,
                risk_level=RiskLevel.MEDIUM,
                grants=(
                    ActionGrant(
                        tenant_id=tenant_id,
                        intent_ids=(IntentId.BONUS_REQUEST,),
                    ),
                ),
                authorization_ttl_seconds=120,
            ),
            ActionPolicy(
                policy_ref=MARK_OPERATOR_REQUIRED_POLICY_REF,
                action=ActionName.MARK_OPERATOR_REQUIRED,
                action_ref=MARK_OPERATOR_REQUIRED_ACTION_REF,
                risk_level=RiskLevel.MEDIUM,
                grants=(
                    ActionGrant(
                        tenant_id=tenant_id,
                        intent_ids=(IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR),
                    ),
                ),
            ),
            ActionPolicy(
                policy_ref=STORE_REPLY_POLICY_REF,
                action=ActionName.STORE_REPLY,
                action_ref=STORE_REPLY_ACTION_REF,
                risk_level=RiskLevel.LOW,
                grants=(
                    ActionGrant(tenant_id=tenant_id, intent_ids=ACTIONABLE_INTENTS),
                ),
            ),
        )
    )


def _binding(action: ActionName) -> ActionBindingLock:
    slug = action.value.replace("_", "-")
    return ActionBindingLock(
        action=action,
        action_ref=_ACTION_REFS[action],
        binding_ref=_ref("action-binding", slug, f"{slug}-binding:v1"),
        executor_ref=_ref("executor", slug, f"{slug}-executor:v1"),
    )


def default_action_dependency_lock(
    model_name: str = DEFAULT_MODEL_NAME,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    *,
    tenant_id: str | None = None,
) -> DependencyLock:
    """The read-only lock plus the pinned actions, policies, and approval authority."""

    del tenant_id

    return DependencyLock(
        scenario=action_scenario_ref(model_name, max_output_tokens),
        prompt_bundle=DEFAULT_PROMPT_REF,
        model_profile=model_profile_ref(model_name, max_output_tokens),
        policies=(
            DEFAULT_POLICY_REF,
            DENY_BY_DEFAULT_POLICY_REF,
            REQUEST_BONUS_POLICY_REF,
            MARK_OPERATOR_REQUIRED_POLICY_REF,
            STORE_REPLY_POLICY_REF,
        ),
        tools=(*READ_TOOL_REFS, CLARIFICATION_STATE_EVIDENCE_SOURCE_REF),
        verifiers=(DEFAULT_VERIFIER_REF, CLARIFICATION_HANDOFF_VERIFIER_REF),
        authenticators=(OPERATOR_AUTHENTICATOR_REF,),
        approval_roles=(PAYOUT_OWNER_ROLE,),
        actions=tuple(_ACTION_REFS[action] for action in ActionName),
        action_bindings=tuple(_binding(action) for action in ActionName),
    )


def default_action_scenario(
    tenant_id: str,
    model_name: str = DEFAULT_MODEL_NAME,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
) -> ScenarioDefinition:
    """The acting scenario answers the same reads but pins the action lock."""

    lock = default_action_dependency_lock(model_name, max_output_tokens)
    return ScenarioDefinition(
        tenant_id=tenant_id,
        scenario_ref=lock.scenario,
        lifecycle_status=ScenarioLifecycleStatus.ACTIVE,
        publication_status=ScenarioPublicationStatus.PUBLISHED,
        supported_intents=tuple(IntentId),
        dependency_lock=lock,
        read_bindings=default_read_bindings(),
    )


class DefaultActingScenarioRepository(ScenarioRepository):
    """Resolve both the pinned read-only scenario and the pinned acting one."""

    def __init__(
        self,
        *,
        model_name: str = DEFAULT_MODEL_NAME,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    ) -> None:
        self._model_name = model_name
        self._max_output_tokens = max_output_tokens

    def get_pinned(
        self,
        *,
        tenant_id: str,
        scenario_ref: VersionedRef,
    ) -> ScenarioDefinition | None:
        if scenario_ref == action_scenario_ref(self._model_name, self._max_output_tokens):
            return default_action_scenario(
                tenant_id,
                self._model_name,
                self._max_output_tokens,
            )
        if scenario_ref == default_scenario_ref(self._model_name, self._max_output_tokens):
            return default_scenario(
                tenant_id,
                self._model_name,
                self._max_output_tokens,
            )
        return None
