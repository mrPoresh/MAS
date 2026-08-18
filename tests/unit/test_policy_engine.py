from __future__ import annotations

import unittest
from datetime import timedelta

from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    MARK_OPERATOR_REQUIRED_ACTION_REF,
    MARK_OPERATOR_REQUIRED_POLICY_REF,
    OPERATOR_AUTHENTICATOR_REF,
    PAYOUT_OWNER_ROLE,
    REQUEST_BONUS_ACTION_REF,
    REQUEST_BONUS_POLICY_REF,
    STORE_REPLY_ACTION_REF,
    STORE_REPLY_POLICY_REF,
    action_scenario_ref,
    default_action_dependency_lock,
    default_action_policy_catalog,
)
from intent_platform.application.default_read_only_scenario import (
    DEFAULT_SCENARIO_REF,
    default_dependency_lock,
)
from intent_platform.application.policy_engine import (
    DenyByDefaultPolicyEngine,
    EmergencyDenyState,
    PolicyEngineError,
    StaticEmergencyDeny,
)
from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    ActionProposal,
    ApprovalRecord,
    ApproverPrincipal,
    AuthorizationRecord,
    MarkOperatorRequiredArgs,
    RequestBonusArgs,
    RevisionFence,
    StoreReplyArgs,
)
from intent_platform.domain.enums import (
    ActionName,
    ApprovalStatus,
    AuthorizationDecision,
    IntentId,
    RiskLevel,
)
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_authorization_allows,
    expected_idempotency_scope,
)
from intent_platform.domain.policies import (
    ActionGrant,
    ActionPolicy,
    ActionPolicyCatalog,
)
from pydantic import ValidationError

from tests.unit.factories import NOW, artifact_ref, meta, ref

TENANT = "tenant-a"


def _context(
    *,
    tenant_id: str = TENANT,
    deadline_seconds: int = 30,
    read_only: bool = False,
    approval_roles: tuple[str, ...] | None = None,
) -> RunContext:
    lock = default_dependency_lock() if read_only else default_action_dependency_lock()
    if approval_roles is not None:
        lock = lock.model_copy(update={"approval_roles": approval_roles})
    return RunContext(
        tenant_id=tenant_id,
        subject_id="user-1",
        conversation_id="conversation-1",
        turn_id="turn-1",
        turn_fingerprint=fingerprint_text("turn"),
        run_id="run-1",
        conversation_revision=4,
        subject_revision=7,
        scenario_ref=DEFAULT_SCENARIO_REF if read_only else action_scenario_ref(),
        dependency_lock=lock,
        deadline_at=NOW + timedelta(seconds=deadline_seconds),
    )


def _fence(context: RunContext) -> RevisionFence:
    return RevisionFence(
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        expected_conversation_revision=context.conversation_revision,
        subject_id=context.subject_id,
        expected_subject_revision=context.subject_revision,
    )


def _proposal(
    context: RunContext,
    *,
    action: ActionName = ActionName.STORE_REPLY,
    intent_id: IntentId = IntentId.PAYOUT_STATUS,
    risk_level: RiskLevel = RiskLevel.LOW,
    fence: RevisionFence | None = None,
    run_id: str = "run-1",
    evidence_run_id: str = "run-1",
) -> ActionProposal:
    revision_fence = fence if fence is not None else _fence(context)
    arguments = _arguments(action, revision_fence)
    action_refs = {
        ActionName.REQUEST_BONUS: REQUEST_BONUS_ACTION_REF,
        ActionName.MARK_OPERATOR_REQUIRED: MARK_OPERATOR_REQUIRED_ACTION_REF,
        ActionName.STORE_REPLY: STORE_REPLY_ACTION_REF,
    }
    return ActionProposal(
        meta=meta("proposal", tenant_id=context.tenant_id, run_id=run_id),
        proposal_id="proposal-1",
        intent_id=intent_id,
        action=action,
        action_ref=action_refs[action],
        arguments=arguments,
        evidence_refs=(
            artifact_ref(
                "evidence-1",
                "evidence_item",
                tenant_id=context.tenant_id,
                run_id=evidence_run_id,
            ),
        ),
        verification_ref=artifact_ref(
            "verification-1",
            "verification_result",
            tenant_id=context.tenant_id,
            run_id=run_id,
        ),
        risk_level=risk_level,
        revision_fence=revision_fence,
        idempotency_scope=expected_idempotency_scope(context, action),
        arguments_fingerprint=arguments.canonical_fingerprint(),
    )


def _arguments(
    action: ActionName,
    fence: RevisionFence,
) -> RequestBonusArgs | MarkOperatorRequiredArgs | StoreReplyArgs:
    if action == ActionName.REQUEST_BONUS:
        return RequestBonusArgs(
            tenant_id=fence.tenant_id,
            subject_id=fence.subject_id,
        )
    if action == ActionName.MARK_OPERATOR_REQUIRED:
        return MarkOperatorRequiredArgs(
            tenant_id=fence.tenant_id,
            conversation_id=fence.conversation_id,
            reason_code="operator_requested",
        )
    return StoreReplyArgs(
        tenant_id=fence.tenant_id,
        conversation_id=fence.conversation_id,
        language="ru",
        text="Готово.",
    )


def high_risk_catalog(tenant_id: str = TENANT) -> ActionPolicyCatalog:
    """No published action is high risk today, so the approval path needs its own.

    request_bonus only records that a subject is worth reviewing; the human gate
    lives in the back office. The approval machinery still has to be exercised,
    so these tests publish a deliberately high-risk variant of it.
    """

    default = default_action_policy_catalog(tenant_id)
    return ActionPolicyCatalog(
        policies=tuple(
            ActionPolicy(
                policy_ref=policy.policy_ref,
                action=policy.action,
                action_ref=policy.action_ref,
                risk_level=RiskLevel.HIGH,
                grants=policy.grants,
                approval_roles=(PAYOUT_OWNER_ROLE,),
                authorization_ttl_seconds=policy.authorization_ttl_seconds,
            )
            if policy.action == ActionName.REQUEST_BONUS
            else policy
            for policy in default.policies
        )
    )


def _engine(
    *,
    catalog: ActionPolicyCatalog | None = None,
    grant_tenant: str = TENANT,
    emergency: StaticEmergencyDeny | None = None,
) -> DenyByDefaultPolicyEngine:
    return DenyByDefaultPolicyEngine(
        deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
        catalog=catalog if catalog is not None else default_action_policy_catalog(grant_tenant),
        emergency=emergency if emergency is not None else StaticEmergencyDeny(),
    )


def _principal(
    *,
    tenant_id: str = TENANT,
    roles: tuple[str, ...] = (PAYOUT_OWNER_ROLE,),
    authenticator: object | None = None,
) -> ApproverPrincipal:
    return ApproverPrincipal(
        tenant_id=tenant_id,
        principal_id="operator-1",
        roles=roles,
        authenticator_ref=(
            authenticator if authenticator is not None else OPERATOR_AUTHENTICATOR_REF
        ),
        authenticated_at=NOW - timedelta(seconds=5),
    )


def _approval(
    authorization: AuthorizationRecord | None = None,
    *,
    status: ApprovalStatus = ApprovalStatus.APPROVED,
    approver_id: str = "operator-1",
    approver_role: str = PAYOUT_OWNER_ROLE,
    expires_at_offset: int = 60,
) -> ApprovalRecord:
    return ApprovalRecord(
        meta=meta("approval"),
        authorization_ref=(
            authorization.to_ref()
            if authorization is not None
            else artifact_ref("authorization-pending", "authorization_record")
        ),
        status=status,
        approver_id=approver_id if status == ApprovalStatus.APPROVED else None,
        approver_role=approver_role if status == ApprovalStatus.APPROVED else None,
        decided_at=NOW - timedelta(seconds=1) if status == ApprovalStatus.APPROVED else None,
        expires_at=NOW + timedelta(seconds=expires_at_offset),
        rationale_code="operator_confirmed" if status == ApprovalStatus.APPROVED else None,
    )


class ActionPolicyContractTests(unittest.TestCase):
    def test_high_risk_requires_approval_roles_and_others_forbid_them(self) -> None:
        with self.assertRaises(ValidationError):
            ActionPolicy(
                policy_ref=REQUEST_BONUS_POLICY_REF,
                action=ActionName.REQUEST_BONUS,
                action_ref=REQUEST_BONUS_ACTION_REF,
                risk_level=RiskLevel.HIGH,
                grants=(ActionGrant(tenant_id=TENANT, intent_ids=(IntentId.BONUS_REQUEST,)),),
            )
        with self.assertRaises(ValidationError):
            ActionPolicy(
                policy_ref=STORE_REPLY_POLICY_REF,
                action=ActionName.STORE_REPLY,
                action_ref=STORE_REPLY_ACTION_REF,
                risk_level=RiskLevel.LOW,
                grants=(ActionGrant(tenant_id=TENANT, intent_ids=(IntentId.PROMOTIONS,)),),
                approval_roles=(PAYOUT_OWNER_ROLE,),
            )

    def test_reference_kinds_are_enforced(self) -> None:
        with self.assertRaises(ValidationError):
            ActionPolicy(
                policy_ref=ref("tool", "not-a-policy"),
                action=ActionName.STORE_REPLY,
                action_ref=STORE_REPLY_ACTION_REF,
                risk_level=RiskLevel.LOW,
                grants=(ActionGrant(tenant_id=TENANT, intent_ids=(IntentId.PROMOTIONS,)),),
            )
        with self.assertRaises(ValidationError):
            ActionPolicy(
                policy_ref=STORE_REPLY_POLICY_REF,
                action=ActionName.STORE_REPLY,
                action_ref=ref("tool", "not-an-action"),
                risk_level=RiskLevel.LOW,
                grants=(ActionGrant(tenant_id=TENANT, intent_ids=(IntentId.PROMOTIONS,)),),
            )

    def test_unknown_intent_can_never_hold_a_grant(self) -> None:
        with self.assertRaises(ValidationError):
            ActionGrant(tenant_id=TENANT, intent_ids=(IntentId.UNKNOWN,))
        with self.assertRaises(ValidationError):
            ActionGrant(
                tenant_id=TENANT,
                intent_ids=(IntentId.PROMOTIONS, IntentId.PROMOTIONS),
            )

    def test_duplicate_tenant_intent_grants_are_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            ActionPolicy(
                policy_ref=STORE_REPLY_POLICY_REF,
                action=ActionName.STORE_REPLY,
                action_ref=STORE_REPLY_ACTION_REF,
                risk_level=RiskLevel.LOW,
                grants=(
                    ActionGrant(tenant_id=TENANT, intent_ids=(IntentId.PROMOTIONS,)),
                    ActionGrant(tenant_id=TENANT, intent_ids=(IntentId.PROMOTIONS,)),
                ),
            )

    def test_catalog_cannot_repeat_an_action_or_a_reference(self) -> None:
        policy = default_action_policy_catalog(TENANT).policies[0]
        with self.assertRaises(ValidationError):
            ActionPolicyCatalog(policies=(policy, policy))

    def test_default_catalog_grants_only_the_intents_that_own_each_action(self) -> None:
        catalog = default_action_policy_catalog(TENANT)
        bonus = catalog.policy_for(ActionName.REQUEST_BONUS)
        operator = catalog.policy_for(ActionName.MARK_OPERATOR_REQUIRED)
        assert bonus is not None and operator is not None

        self.assertTrue(
            bonus.grants_action(tenant_id=TENANT, intent_id=IntentId.BONUS_REQUEST)
        )
        self.assertFalse(
            bonus.grants_action(tenant_id=TENANT, intent_id=IntentId.BONUS_ELIGIBILITY)
        )
        self.assertFalse(
            bonus.grants_action(tenant_id="tenant-b", intent_id=IntentId.BONUS_REQUEST)
        )
        self.assertTrue(
            operator.grants_action(tenant_id=TENANT, intent_id=IntentId.HUMAN_OPERATOR)
        )
        # Recording that a subject is worth reviewing moves no value, so it needs
        # no in-band approval; the back office owns the decision that follows.
        self.assertEqual(RiskLevel.MEDIUM, bonus.risk_level)
        self.assertEqual((), bonus.approval_roles)

    def test_no_published_action_currently_requires_an_in_band_approval(self) -> None:
        catalog = default_action_policy_catalog(TENANT)

        self.assertTrue(
            all(policy.risk_level != RiskLevel.HIGH for policy in catalog.policies)
        )
        self.assertTrue(all(not policy.approval_roles for policy in catalog.policies))


class EmergencyDenyTests(unittest.TestCase):
    def test_an_active_deny_must_advance_the_epoch(self) -> None:
        with self.assertRaises(ValidationError):
            EmergencyDenyState(
                tenant_id=TENANT,
                epoch=0,
                denied_actions=(ActionName.REQUEST_BONUS,),
            )
        with self.assertRaises(ValidationError):
            EmergencyDenyState(tenant_id=TENANT, epoch=0, denies_all_actions=True)

    def test_total_deny_cannot_also_enumerate_actions(self) -> None:
        with self.assertRaises(ValidationError):
            EmergencyDenyState(
                tenant_id=TENANT,
                epoch=2,
                denied_actions=(ActionName.STORE_REPLY,),
                denies_all_actions=True,
            )

    def test_unknown_tenant_defaults_to_a_quiet_epoch_zero(self) -> None:
        state = StaticEmergencyDeny().current(tenant_id=TENANT)

        self.assertEqual(0, state.epoch)
        self.assertFalse(state.denies(ActionName.STORE_REPLY))

    def test_static_switch_rejects_a_repeated_tenant(self) -> None:
        with self.assertRaises(ValueError):
            StaticEmergencyDeny(
                EmergencyDenyState(tenant_id=TENANT, epoch=1),
                EmergencyDenyState(tenant_id=TENANT, epoch=2),
            )


class DenyByDefaultAuthorizationTests(unittest.TestCase):
    def authorize(
        self,
        *,
        context: RunContext | None = None,
        proposal: ActionProposal | None = None,
        engine: DenyByDefaultPolicyEngine | None = None,
        **kwargs: object,
    ) -> AuthorizationRecord:
        run_context = context if context is not None else _context()
        return (engine or _engine()).authorize(
            run_context,
            proposal if proposal is not None else _proposal(run_context),
            now=NOW,
            **kwargs,  # type: ignore[arg-type]
        )

    def test_granted_low_risk_action_is_allowed_and_survives_the_invariant(self) -> None:
        context = _context()
        proposal = _proposal(context)

        record = self.authorize(context=context, proposal=proposal)

        self.assertEqual(AuthorizationDecision.ALLOWED, record.decision)
        self.assertEqual(("policy_grant_matched",), record.reason_codes)
        self.assertEqual(RiskLevel.LOW, record.risk_level)
        self.assertEqual(
            (DENY_BY_DEFAULT_POLICY_REF, STORE_REPLY_POLICY_REF),
            record.policy_refs,
        )
        self.assertEqual(proposal.revision_fence, record.checked_revision_fence)
        self.assertEqual(context.subject_id, record.checked_subject_id)
        self.assertEqual(0, record.emergency_deny_epoch)
        assert_authorization_allows(context, proposal, record, NOW)

    def test_medium_risk_action_needs_no_human_approval(self) -> None:
        context = _context()
        proposal = _proposal(
            context,
            action=ActionName.MARK_OPERATOR_REQUIRED,
            intent_id=IntentId.HUMAN_OPERATOR,
            risk_level=RiskLevel.MEDIUM,
        )

        record = self.authorize(context=context, proposal=proposal)

        self.assertEqual(AuthorizationDecision.ALLOWED, record.decision)
        self.assertEqual(
            (DENY_BY_DEFAULT_POLICY_REF, MARK_OPERATOR_REQUIRED_POLICY_REF),
            record.policy_refs,
        )
        assert_authorization_allows(context, proposal, record, NOW)

    def test_authorization_expires_no_later_than_its_run(self) -> None:
        context = _context(deadline_seconds=10)

        record = self.authorize(context=context)

        self.assertEqual(context.deadline_at, record.valid_until)

    def test_action_without_a_pinned_policy_is_denied_as_prohibited(self) -> None:
        catalog = ActionPolicyCatalog(
            policies=(default_action_policy_catalog(TENANT).policies[2],)
        )
        context = _context()
        proposal = _proposal(
            context,
            action=ActionName.MARK_OPERATOR_REQUIRED,
            intent_id=IntentId.HUMAN_OPERATOR,
            risk_level=RiskLevel.MEDIUM,
        )

        record = self.authorize(
            context=context,
            proposal=proposal,
            engine=_engine(catalog=catalog),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(("action_has_no_pinned_policy",), record.reason_codes)
        self.assertEqual(RiskLevel.PROHIBITED, record.risk_level)
        self.assertEqual((DENY_BY_DEFAULT_POLICY_REF,), record.policy_refs)
        with self.assertRaises(InvariantViolation):
            assert_authorization_allows(context, proposal, record, NOW)

    def test_another_tenants_grant_never_authorizes_this_tenant(self) -> None:
        record = self.authorize(engine=_engine(grant_tenant="tenant-b"))

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(("tenant_intent_has_no_action_grant",), record.reason_codes)

    def test_intent_outside_the_grant_is_denied(self) -> None:
        context = _context()
        proposal = _proposal(
            context,
            action=ActionName.MARK_OPERATOR_REQUIRED,
            intent_id=IntentId.PROMOTIONS,
            risk_level=RiskLevel.MEDIUM,
        )

        record = self.authorize(context=context, proposal=proposal)

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(("tenant_intent_has_no_action_grant",), record.reason_codes)

    def test_a_proposal_cannot_set_its_own_risk_level(self) -> None:
        context = _context()
        understated = _proposal(
            context,
            action=ActionName.REQUEST_BONUS,
            intent_id=IntentId.BONUS_REQUEST,
            risk_level=RiskLevel.LOW,
        )

        record = self.authorize(context=context, proposal=understated)

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(("proposal_risk_does_not_match_policy",), record.reason_codes)

    def test_prohibited_policy_can_never_produce_an_allowance(self) -> None:
        catalog = ActionPolicyCatalog(
            policies=(
                ActionPolicy(
                    policy_ref=STORE_REPLY_POLICY_REF,
                    action=ActionName.STORE_REPLY,
                    action_ref=STORE_REPLY_ACTION_REF,
                    risk_level=RiskLevel.PROHIBITED,
                    grants=(
                        ActionGrant(
                            tenant_id=TENANT,
                            intent_ids=(IntentId.PAYOUT_STATUS,),
                        ),
                    ),
                ),
            )
        )
        context = _context()
        proposal = _proposal(context, risk_level=RiskLevel.PROHIBITED)

        record = self.authorize(
            context=context,
            proposal=proposal,
            engine=_engine(catalog=catalog),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(("action_is_prohibited",), record.reason_codes)

    def test_read_only_dependency_lock_cannot_authorize_any_action(self) -> None:
        context = _context(read_only=True)
        proposal = _proposal(context)

        record = self.authorize(context=context, proposal=proposal)

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(
            ("deny_by_default_policy_is_not_pinned",),
            record.reason_codes,
        )

    def test_action_outside_the_dependency_lock_is_denied(self) -> None:
        context = _context()
        stripped = context.dependency_lock.model_copy(
            update={"actions": (), "action_bindings": ()}
        )

        record = self.authorize(
            context=context.model_copy(update={"dependency_lock": stripped}),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(("action_is_not_pinned",), record.reason_codes)

    def test_action_without_an_executor_binding_is_denied(self) -> None:
        context = _context()
        unbound = context.dependency_lock.model_copy(update={"action_bindings": ()})

        record = self.authorize(
            context=context.model_copy(update={"dependency_lock": unbound}),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(
            ("action_has_no_pinned_executor_binding",),
            record.reason_codes,
        )

    def test_stale_revisions_are_denied(self) -> None:
        context = _context()
        cases = {
            "conversation_revision_is_stale": {"expected_conversation_revision": 5},
            "subject_revision_is_stale": {"expected_subject_revision": 8},
            "fence_subject_mismatch": {"subject_id": "user-2"},
            "fence_conversation_mismatch": {"conversation_id": "conversation-2"},
        }
        for reason_code, update in cases.items():
            with self.subTest(reason_code=reason_code):
                fence = _fence(context).model_copy(update=update)
                proposal = _proposal(context).model_copy(
                    update={"revision_fence": fence}
                )

                record = self.authorize(context=context, proposal=proposal)

                self.assertEqual(AuthorizationDecision.DENIED, record.decision)
                self.assertEqual((reason_code,), record.reason_codes)

    def test_a_foreign_run_cannot_borrow_this_runs_authority(self) -> None:
        context = _context()
        cases = {
            "proposal_is_outside_the_run_scope": {"run_id": "run-2"},
            "proposal_evidence_is_outside_the_run_scope": {"evidence_run_id": "run-2"},
        }
        for reason_code, kwargs in cases.items():
            with self.subTest(reason_code=reason_code):
                record = self.authorize(
                    context=context,
                    proposal=_proposal(context, **kwargs),  # type: ignore[arg-type]
                )

                self.assertEqual(AuthorizationDecision.DENIED, record.decision)
                self.assertEqual((reason_code,), record.reason_codes)

    def test_expired_run_deadline_is_denied(self) -> None:
        context = _context(deadline_seconds=0)

        record = self.authorize(context=context)

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(("run_deadline_expired",), record.reason_codes)

    def test_emergency_deny_revokes_and_records_its_epoch(self) -> None:
        emergency = StaticEmergencyDeny(
            EmergencyDenyState(
                tenant_id=TENANT,
                epoch=5,
                denied_actions=(ActionName.STORE_REPLY,),
            )
        )

        record = self.authorize(engine=_engine(emergency=emergency))

        self.assertEqual(AuthorizationDecision.REVOKED, record.decision)
        self.assertEqual(("emergency_deny_is_active",), record.reason_codes)
        self.assertEqual(5, record.emergency_deny_epoch)

    def test_a_total_emergency_deny_stops_every_action(self) -> None:
        emergency = StaticEmergencyDeny(
            EmergencyDenyState(tenant_id=TENANT, epoch=9, denies_all_actions=True)
        )
        engine = _engine(emergency=emergency)
        context = _context()

        for action, intent, risk in (
            (ActionName.STORE_REPLY, IntentId.PAYOUT_STATUS, RiskLevel.LOW),
            (ActionName.MARK_OPERATOR_REQUIRED, IntentId.HUMAN_OPERATOR, RiskLevel.MEDIUM),
            (ActionName.REQUEST_BONUS, IntentId.BONUS_REQUEST, RiskLevel.MEDIUM),
        ):
            with self.subTest(action=action):
                record = self.authorize(
                    context=context,
                    proposal=_proposal(
                        context, action=action, intent_id=intent, risk_level=risk
                    ),
                    engine=engine,
                )

                self.assertEqual(AuthorizationDecision.REVOKED, record.decision)
                self.assertEqual(9, record.emergency_deny_epoch)

    def test_a_live_epoch_is_carried_into_an_allowance(self) -> None:
        emergency = StaticEmergencyDeny(
            EmergencyDenyState(
                tenant_id=TENANT,
                epoch=4,
                denied_actions=(ActionName.REQUEST_BONUS,),
            )
        )

        record = self.authorize(engine=_engine(emergency=emergency))

        self.assertEqual(AuthorizationDecision.ALLOWED, record.decision)
        self.assertEqual(4, record.emergency_deny_epoch)

    def test_a_naive_clock_produces_no_decision_at_all(self) -> None:
        context = _context()
        with self.assertRaises(PolicyEngineError):
            _engine().authorize(
                context,
                _proposal(context),
                now=NOW.replace(tzinfo=None),
            )

    def test_the_same_inputs_always_produce_the_same_record(self) -> None:
        context = _context()
        proposal = _proposal(context)
        engine = _engine()

        first = engine.authorize(context, proposal, now=NOW)
        second = engine.authorize(context, proposal, now=NOW)

        self.assertEqual(first, second)
        self.assertEqual(first.to_ref(), second.to_ref())


class HighRiskApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = _context()
        self.proposal = _proposal(
            self.context,
            action=ActionName.REQUEST_BONUS,
            intent_id=IntentId.BONUS_REQUEST,
            risk_level=RiskLevel.HIGH,
        )
        self.engine = _engine(catalog=high_risk_catalog())

    def authorize(
        self,
        *,
        approval: ApprovalRecord | None = None,
        approver_principal: ApproverPrincipal | None = None,
        context: RunContext | None = None,
    ) -> AuthorizationRecord:
        return self.engine.authorize(
            context if context is not None else self.context,
            self.proposal,
            now=NOW,
            approval=approval,
            approver_principal=approver_principal,
        )

    def test_high_risk_without_approval_is_not_a_denial_but_a_request(self) -> None:
        record = self.authorize()

        self.assertEqual(AuthorizationDecision.APPROVAL_REQUIRED, record.decision)
        self.assertEqual(("high_risk_requires_human_approval",), record.reason_codes)
        self.assertEqual(RiskLevel.HIGH, record.risk_level)
        with self.assertRaises(InvariantViolation):
            assert_authorization_allows(self.context, self.proposal, record, NOW)

    def test_an_approval_without_its_principal_still_requires_approval(self) -> None:
        record = self.authorize(approval=_approval())

        self.assertEqual(AuthorizationDecision.APPROVAL_REQUIRED, record.decision)

    def test_verified_approval_allows_and_survives_the_execution_invariant(self) -> None:
        principal = _principal()
        # The engine is deterministic for one (context, proposal, clock), so the
        # operator can approve the exact record the second call reproduces.
        provisional = self.authorize(approval=_approval(), approver_principal=principal)
        approval = _approval(provisional)

        record = self.authorize(approval=approval, approver_principal=principal)

        self.assertEqual(provisional, record)
        self.assertEqual(AuthorizationDecision.ALLOWED, record.decision)
        self.assertEqual(
            ("policy_grant_matched", "human_approval_verified"),
            record.reason_codes,
        )
        self.assertEqual(
            (DENY_BY_DEFAULT_POLICY_REF, REQUEST_BONUS_POLICY_REF),
            record.policy_refs,
        )
        assert_authorization_allows(
            self.context,
            self.proposal,
            record,
            NOW,
            approval,
            principal,
        )

    def test_a_role_the_principal_does_not_hold_cannot_approve(self) -> None:
        record = self.authorize(
            approval=_approval(),
            approver_principal=_principal(roles=("support_agent",)),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(
            ("approval_role_is_not_held_by_the_authenticated_principal",),
            record.reason_codes,
        )

    def test_a_role_outside_the_action_policy_cannot_approve(self) -> None:
        context = _context(approval_roles=(PAYOUT_OWNER_ROLE, "support_agent"))

        record = self.authorize(
            context=context,
            approval=_approval(approver_role="support_agent"),
            approver_principal=_principal(roles=("support_agent",)),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(
            ("approval_role_is_not_allowed_by_the_action_policy",),
            record.reason_codes,
        )

    def test_a_role_outside_the_dependency_lock_cannot_approve(self) -> None:
        record = self.authorize(
            context=_context(approval_roles=()),
            approval=_approval(),
            approver_principal=_principal(),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(
            ("approval_role_is_not_pinned_by_the_dependency_lock",),
            record.reason_codes,
        )

    def test_an_unpinned_authenticator_cannot_vouch_for_a_principal(self) -> None:
        record = self.authorize(
            approval=_approval(),
            approver_principal=_principal(
                authenticator=ref("authenticator", "self-signed")
            ),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(
            ("approver_authenticator_is_not_pinned",),
            record.reason_codes,
        )

    def test_a_principal_from_another_tenant_cannot_approve(self) -> None:
        record = self.authorize(
            approval=_approval(),
            approver_principal=_principal(tenant_id="tenant-b"),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(("approver_principal_tenant_mismatch",), record.reason_codes)

    def test_an_approval_naming_another_principal_is_denied(self) -> None:
        record = self.authorize(
            approval=_approval(approver_id="operator-2"),
            approver_principal=_principal(),
        )

        self.assertEqual(AuthorizationDecision.DENIED, record.decision)
        self.assertEqual(
            ("approval_does_not_match_the_authenticated_principal",),
            record.reason_codes,
        )

    def test_a_pending_or_expired_approval_is_denied(self) -> None:
        pending = self.authorize(
            approval=_approval(status=ApprovalStatus.PENDING),
            approver_principal=_principal(),
        )
        expired = self.authorize(
            approval=_approval(expires_at_offset=-1),
            approver_principal=_principal(),
        )

        self.assertEqual(("approval_is_not_approved",), pending.reason_codes)
        self.assertEqual(("approval_expired",), expired.reason_codes)
        self.assertEqual(AuthorizationDecision.DENIED, pending.decision)
        self.assertEqual(AuthorizationDecision.DENIED, expired.decision)


if __name__ == "__main__":
    unittest.main()
