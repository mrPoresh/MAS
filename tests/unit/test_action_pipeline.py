from __future__ import annotations

import logging
import unittest
from datetime import timedelta

from intent_platform.application.action_commit import (
    ActionCommitDisposition,
    ActionCommitGate,
    ActivationState,
)
from intent_platform.application.action_pipeline import (
    ActionPipeline,
    ActionPipelineDisposition,
    ActionPipelineError,
    ActionPipelineOutcome,
    ActionPreviewDisposition,
)
from intent_platform.application.action_proposer import (
    ActionProposer,
    ProposalDisposition,
)
from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    MARK_OPERATOR_REQUIRED_ACTION_REF,
    OPERATOR_AUTHENTICATOR_REF,
    PAYOUT_OWNER_ROLE,
    REQUEST_BONUS_ACTION_REF,
    action_scenario_ref,
    default_action_dependency_lock,
    default_action_policy_catalog,
)
from intent_platform.application.default_read_only_scenario import (
    ACCOUNT_PROFILE_TOOL_REF,
    DEFAULT_POLICY_REF,
    DEFAULT_VERIFIER_REF,
)
from intent_platform.application.policy_engine import (
    DenyByDefaultPolicyEngine,
    EmergencyDenyState,
    StaticEmergencyDeny,
)
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import (
    ArtifactMeta,
    fingerprint_artifact_refs,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    ApprovalRecord,
    ApproverPrincipal,
    IntentVerification,
    MarkOperatorRequiredArgs,
    RequestBonusArgs,
    VerificationResult,
)
from intent_platform.domain.enums import (
    ActionName,
    ApprovalStatus,
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
    RiskLevel,
    RunStatus,
    SemanticStatus,
    VerificationDecision,
)
from intent_platform.domain.evidence import EvidenceFact, EvidenceItem
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.invariants import (
    assert_authorization_allows,
    assert_command_chain,
)
from intent_platform.domain.policies import ActionPolicyCatalog
from intent_platform.observability import (
    FlowEvent,
    FlowRecorder,
    set_flow_recorder,
)
from pydantic import ValidationError

from tests.unit.factories import NOW
from tests.unit.test_policy_engine import high_risk_catalog

TENANT = "tenant-a"
SUBJECT = "user-1"
CONVERSATION = "conversation-1"


class _CaptureExporter:
    def __init__(self) -> None:
        self.events: list[FlowEvent] = []

    def export(self, event: FlowEvent) -> None:
        self.events.append(event)


def _meta(artifact_id: str) -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id=TENANT,
        run_id="run-1",
        created_at=NOW,
    )


def _context(*, deadline_seconds: int = 30) -> RunContext:
    lock = default_action_dependency_lock()
    return RunContext(
        tenant_id=TENANT,
        subject_id=SUBJECT,
        conversation_id=CONVERSATION,
        turn_id="turn-1",
        turn_fingerprint=fingerprint_text("turn"),
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text("model-input"),
        run_id="run-1",
        conversation_revision=4,
        subject_revision=7,
        scenario_ref=action_scenario_ref(),
        dependency_lock=lock,
        deadline_at=NOW + timedelta(seconds=deadline_seconds),
    )


def _evidence(intent_id: IntentId, *, suffix: str = "") -> EvidenceItem:
    return EvidenceItem(
        meta=_meta(f"evidence-{intent_id.value}{suffix}"),
        evidence_id=f"evidence-{intent_id.value}{suffix}",
        intent_id=intent_id,
        subject_id=SUBJECT,
        purpose="verify loyalty bonus roles",
        source_ref=ACCOUNT_PROFILE_TOOL_REF,
        revision_scope=EvidenceRevisionScope.SUBJECT,
        resource_id=SUBJECT,
        source_revision=7,
        observed_at=NOW,
        fresh_until=NOW + timedelta(seconds=30),
        authority=EvidenceAuthority.AUTHORITATIVE,
        classification="account.roles",
        facts=(
            EvidenceFact(
                meta=_meta(f"fact-{intent_id.value}{suffix}"),
                name="account.role",
                raw_value="player",
                normalized_value="player",
            ),
        ),
    )


def _verification(
    *intents: tuple[IntentId, VerificationDecision],
    evidence: tuple[EvidenceItem, ...],
) -> VerificationResult:
    results = tuple(
        IntentVerification(
            meta=_meta(f"intent-verification-{intent_id.value}"),
            intent_id=intent_id,
            decision=decision,
            reason_codes=("bonus.eligible_request_not_submitted",),
            evidence_refs=(item.to_ref(),),
        )
        for (intent_id, decision), item in zip(intents, evidence, strict=True)
    )
    refs = tuple(ref for result in results for ref in result.evidence_refs)
    return VerificationResult(
        meta=_meta("verification"),
        verifier_ref=DEFAULT_VERIFIER_REF,
        policy_refs=(DEFAULT_POLICY_REF,),
        intent_results=results,
        aggregate_decision=VerificationDecision.APPROVED
        if all(decision == VerificationDecision.APPROVED for _, decision in intents)
        else VerificationDecision.HANDOFF,
        evidence_bundle_fingerprint=fingerprint_artifact_refs(refs),
    )


def _bonus_case() -> tuple[VerificationResult, tuple[EvidenceItem, ...]]:
    item = _evidence(IntentId.BONUS_REQUEST)
    return (
        _verification(
            (IntentId.BONUS_REQUEST, VerificationDecision.APPROVED),
            evidence=(item,),
        ),
        (item,),
    )


def _understanding(
    intent_id: IntentId = IntentId.BONUS_REQUEST,
    *,
    explicit_action_requested: bool = True,
    context: RunContext | None = None,
) -> UnderstandingResult:
    active_context = context if context is not None else _context()
    return UnderstandingResult(
        meta=ArtifactMeta(
            artifact_id="understanding-current-turn",
            tenant_id=active_context.tenant_id,
            run_id=active_context.run_id,
            created_at=NOW,
            schema_version="2.0",
        ),
        turn_fingerprint=active_context.turn_fingerprint,
        model_input_fingerprint=(
            active_context.model_input_fingerprint or fingerprint_text("model-input")
        ),
        language="en",
        semantic_status=SemanticStatus.COMPLETE,
        intents=(
            IntentHypothesis(
                meta=ArtifactMeta(
                    artifact_id=f"intent-current-{intent_id.value}",
                    tenant_id=active_context.tenant_id,
                    run_id=active_context.run_id,
                    created_at=NOW,
                ),
                intent_id=intent_id,
                confidence=0.99,
                explicit_action_requested=explicit_action_requested,
            ),
        ),
        model_profile_ref=active_context.dependency_lock.model_profile,
        prompt_ref=active_context.dependency_lock.prompt_bundle,
    )


def _operator_case() -> tuple[VerificationResult, tuple[EvidenceItem, ...]]:
    item = _evidence(IntentId.HUMAN_OPERATOR)
    return (
        _verification(
            (IntentId.HUMAN_OPERATOR, VerificationDecision.APPROVED),
            evidence=(item,),
        ),
        (item,),
    )


class _Activation:
    def __init__(self, state: ActivationState) -> None:
        self.state = state

    def read_activation(self, context: RunContext) -> ActivationState:
        return self.state


class _CountingActivation(_Activation):
    def __init__(self, state: ActivationState) -> None:
        super().__init__(state)
        self.calls = 0

    def read_activation(self, context: RunContext) -> ActivationState:
        self.calls += 1
        return super().read_activation(context)


def _activation(**overrides: object) -> ActivationState:
    values: dict[str, object] = {
        "tenant_id": TENANT,
        "conversation_id": CONVERSATION,
        "subject_id": SUBJECT,
        "conversation_revision": 4,
        "subject_revision": 7,
        "emergency_deny_epoch": 0,
        "scenario_active": True,
        "subject_active": True,
        "observed_at": NOW,
    }
    values.update(overrides)
    return ActivationState.model_validate(values)


def _active_run(*, status: RunStatus = RunStatus.VERIFIED) -> ActiveRunFence:
    return ActiveRunFence(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        turn_id="turn-1",
        run_id="run-1",
        run_revision=3,
        conversation_revision=4,
        turn_high_watermark=4,
        status=status,
    )


def _principal() -> ApproverPrincipal:
    return ApproverPrincipal(
        tenant_id=TENANT,
        principal_id="operator-1",
        roles=(PAYOUT_OWNER_ROLE,),
        authenticator_ref=OPERATOR_AUTHENTICATOR_REF,
        authenticated_at=NOW - timedelta(seconds=5),
    )


def _approval(authorization_ref: object = None) -> ApprovalRecord:
    from tests.unit.factories import artifact_ref

    return ApprovalRecord(
        meta=_meta("approval"),
        authorization_ref=(
            authorization_ref
            if authorization_ref is not None
            else artifact_ref("authorization-pending", "authorization_record")
        ),
        status=ApprovalStatus.APPROVED,
        approver_id="operator-1",
        approver_role=PAYOUT_OWNER_ROLE,
        decided_at=NOW - timedelta(seconds=1),
        expires_at=NOW + timedelta(seconds=60),
        rationale_code="operator_confirmed",
    )


def _pipeline(
    *,
    activation: ActivationState | None = None,
    emergency: StaticEmergencyDeny | None = None,
    catalog: ActionPolicyCatalog | None = None,
) -> ActionPipeline:
    policies = catalog if catalog is not None else default_action_policy_catalog(TENANT)
    return ActionPipeline(
        proposer=ActionProposer(catalog=policies),
        engine=DenyByDefaultPolicyEngine(
            deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
            catalog=policies,
            emergency=emergency if emergency is not None else StaticEmergencyDeny(),
        ),
        gate=ActionCommitGate(
            activation=_Activation(activation if activation is not None else _activation())
        ),
    )


class ActionProposerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = _context()
        self.proposer = ActionProposer(catalog=default_action_policy_catalog(TENANT))

    def test_an_approved_bonus_intent_produces_a_supported_proposal(self) -> None:
        verification, evidence = _bonus_case()

        proposed = self.proposer.propose(
            self.context,
            verification,
            evidence,
            understanding=_understanding(context=self.context),
            now=NOW,
        )

        self.assertEqual(ProposalDisposition.PROPOSED, proposed.disposition)
        assert proposed.proposal is not None and proposed.verification is not None
        self.assertEqual(ActionName.REQUEST_BONUS, proposed.proposal.action)
        self.assertEqual(REQUEST_BONUS_ACTION_REF, proposed.proposal.action_ref)
        self.assertEqual(RiskLevel.MEDIUM, proposed.proposal.risk_level)
        self.assertEqual(
            RequestBonusArgs(tenant_id=TENANT, subject_id=SUBJECT),
            proposed.proposal.arguments,
        )
        self.assertEqual(4, proposed.proposal.revision_fence.expected_conversation_revision)
        self.assertEqual(7, proposed.proposal.revision_fence.expected_subject_revision)

    def test_bonus_request_requires_an_explicit_signal_from_this_turn(self) -> None:
        verification, evidence = _bonus_case()
        current = _understanding(context=self.context)
        cases = (
            current.model_copy(
                update={
                    "intents": (
                        current.intents[0].model_copy(
                            update={"explicit_action_requested": False}
                        ),
                    )
                }
            ),
            current.model_copy(update={"turn_fingerprint": fingerprint_text("older-turn")}),
        )

        for signal in cases:
            with self.subTest(signal=signal):
                proposed = self.proposer.propose(
                    self.context,
                    verification,
                    evidence,
                    understanding=signal,
                    now=NOW,
                )

                self.assertEqual(ProposalDisposition.NO_ACTION, proposed.disposition)

    def test_bonus_request_requires_the_exact_eligible_reason(self) -> None:
        verification, evidence = _bonus_case()
        pending_result = verification.intent_results[0].model_copy(
            update={"reason_codes": ("bonus.request_in_review",)}
        )
        pending = verification.model_copy(update={"intent_results": (pending_result,)})

        proposed = self.proposer.propose(
            self.context,
            pending,
            evidence,
            understanding=_understanding(context=self.context),
            now=NOW,
        )

        self.assertEqual(ProposalDisposition.NO_ACTION, proposed.disposition)

    def test_bonus_request_status_never_owns_the_business_action(self) -> None:
        item = _evidence(IntentId.BONUS_REQUEST_STATUS)
        verification = _verification(
            (IntentId.BONUS_REQUEST_STATUS, VerificationDecision.APPROVED),
            evidence=(item,),
        )

        proposed = self.proposer.propose(
            self.context,
            verification,
            (item,),
            understanding=_understanding(
                IntentId.BONUS_REQUEST_STATUS,
                explicit_action_requested=True,
                context=self.context,
            ),
            now=NOW,
        )

        self.assertEqual(ProposalDisposition.NO_ACTION, proposed.disposition)

    def test_the_acting_verification_is_derived_not_mutated(self) -> None:
        verification, evidence = _bonus_case()

        proposed = self.proposer.propose(
            self.context,
            verification,
            evidence,
            understanding=_understanding(context=self.context),
            now=NOW,
        )

        assert proposed.verification is not None
        self.assertFalse(any(r.action_allowed for r in verification.intent_results))
        self.assertTrue(proposed.verification.intent_results[0].action_allowed)
        self.assertNotEqual(verification.to_ref(), proposed.verification.to_ref())
        self.assertEqual(verification.verifier_ref, proposed.verification.verifier_ref)
        self.assertEqual(
            verification.intent_results[0].evidence_refs,
            proposed.verification.intent_results[0].evidence_refs,
        )

    def test_an_operator_intent_proposes_a_handoff_with_its_reason(self) -> None:
        verification, evidence = _operator_case()

        proposed = self.proposer.propose(
            self.context,
            verification,
            evidence,
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            now=NOW,
        )

        assert proposed.proposal is not None
        self.assertEqual(ActionName.MARK_OPERATOR_REQUIRED, proposed.proposal.action)
        self.assertEqual(MARK_OPERATOR_REQUIRED_ACTION_REF, proposed.proposal.action_ref)
        self.assertEqual(RiskLevel.MEDIUM, proposed.proposal.risk_level)
        self.assertEqual(
            MarkOperatorRequiredArgs(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
                reason_code="bonus.eligible_request_not_submitted",
            ),
            proposed.proposal.arguments,
        )

    def test_an_intent_with_no_owned_action_proposes_nothing(self) -> None:
        item = _evidence(IntentId.PROMOTIONS)
        verification = _verification(
            (IntentId.PROMOTIONS, VerificationDecision.APPROVED),
            evidence=(item,),
        )

        proposed = self.proposer.propose(
            self.context,
            verification,
            (item,),
            understanding=_understanding(IntentId.PROMOTIONS, context=self.context),
            now=NOW,
        )

        self.assertEqual(ProposalDisposition.NO_ACTION, proposed.disposition)
        self.assertEqual("no_intent_owns_a_granted_action", proposed.reason_code)

    def test_an_approved_greeting_proposes_nothing(self) -> None:
        # A greeting is APPROVED so that it cannot drag the aggregate down, which
        # puts it on the one path that reaches the proposer. It owns no action,
        # and the verifier gives it no Evidence, so it stops here twice over.
        item = _evidence(IntentId.GREETING)
        verification = _verification(
            (IntentId.GREETING, VerificationDecision.APPROVED),
            evidence=(item,),
        )

        proposed = self.proposer.propose(
            self.context,
            verification,
            (item,),
            understanding=_understanding(IntentId.GREETING, context=self.context),
            now=NOW,
        )

        self.assertEqual(ProposalDisposition.NO_ACTION, proposed.disposition)
        self.assertEqual("no_intent_owns_a_granted_action", proposed.reason_code)

    def test_an_unapproved_verification_proposes_nothing(self) -> None:
        item = _evidence(IntentId.BONUS_REQUEST)
        verification = _verification(
            (IntentId.BONUS_REQUEST, VerificationDecision.HANDOFF),
            evidence=(item,),
        )

        proposed = self.proposer.propose(
            self.context,
            verification,
            (item,),
            understanding=_understanding(context=self.context),
            now=NOW,
        )

        self.assertEqual(ProposalDisposition.NO_ACTION, proposed.disposition)
        self.assertEqual("verification_did_not_approve", proposed.reason_code)

    def test_another_tenants_catalog_proposes_nothing(self) -> None:
        verification, evidence = _bonus_case()
        proposer = ActionProposer(catalog=default_action_policy_catalog("tenant-b"))

        proposed = proposer.propose(
            self.context,
            verification,
            evidence,
            understanding=_understanding(context=self.context),
            now=NOW,
        )

        self.assertEqual(ProposalDisposition.NO_ACTION, proposed.disposition)
        self.assertEqual("no_intent_owns_a_granted_action", proposed.reason_code)

    def test_a_read_only_lock_can_never_be_proposed_against(self) -> None:
        from intent_platform.application.default_read_only_scenario import (
            DEFAULT_SCENARIO_REF,
            default_dependency_lock,
        )

        verification, evidence = _bonus_case()
        read_only = self.context.model_copy(
            update={
                "dependency_lock": default_dependency_lock(),
                "scenario_ref": DEFAULT_SCENARIO_REF,
            }
        )

        proposed = self.proposer.propose(
            read_only,
            verification,
            evidence,
            understanding=_understanding(context=read_only),
            now=NOW,
        )

        self.assertEqual(ProposalDisposition.NO_ACTION, proposed.disposition)

    def test_at_most_one_action_is_proposed_per_run(self) -> None:
        bonus = _evidence(IntentId.BONUS_REQUEST)
        operator = _evidence(IntentId.HUMAN_OPERATOR)
        verification = _verification(
            (IntentId.BONUS_REQUEST, VerificationDecision.APPROVED),
            (IntentId.HUMAN_OPERATOR, VerificationDecision.APPROVED),
            evidence=(bonus, operator),
        )

        proposed = self.proposer.propose(
            self.context,
            verification,
            (bonus, operator),
            understanding=_understanding(context=self.context),
            now=NOW,
        )

        assert proposed.proposal is not None and proposed.verification is not None
        self.assertEqual(ActionName.REQUEST_BONUS, proposed.proposal.action)
        self.assertEqual(
            1,
            sum(1 for r in proposed.verification.intent_results if r.action_allowed),
        )

    def test_a_naive_clock_is_refused(self) -> None:
        verification, evidence = _bonus_case()
        with self.assertRaises(ValueError):
            self.proposer.propose(
                self.context,
                verification,
                evidence,
                understanding=_understanding(context=self.context),
                now=NOW.replace(tzinfo=None),
            )


class ActionPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = _context()

    def tearDown(self) -> None:
        set_flow_recorder(None)

    def test_a_medium_risk_action_prepares_a_command_for_the_run_commit(self) -> None:
        verification, evidence = _operator_case()
        pipeline = _pipeline()

        outcome = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.disposition)
        assert outcome.command is not None and outcome.commit is not None
        self.assertEqual(ActionName.MARK_OPERATOR_REQUIRED, outcome.command.action)
        self.assertEqual(
            ActionCommitDisposition.COMMITTED,
            outcome.commit.disposition,
        )
        self.assertEqual(outcome.command.command_id, outcome.commit.commit.command_id)  # type: ignore[union-attr]

    def test_cross_run_understanding_with_same_input_hash_stops_before_commit(self) -> None:
        verification, evidence = _operator_case()
        activation = _CountingActivation(_activation())
        catalog = default_action_policy_catalog(TENANT)
        pipeline = ActionPipeline(
            proposer=ActionProposer(catalog=catalog),
            engine=DenyByDefaultPolicyEngine(
                deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
                catalog=catalog,
                emergency=StaticEmergencyDeny(),
            ),
            gate=ActionCommitGate(activation=activation),
        )
        foreign = _understanding(IntentId.HUMAN_OPERATOR, context=self.context).model_copy(
            update={
                "meta": _understanding(
                    IntentId.HUMAN_OPERATOR, context=self.context
                ).meta.model_copy(update={"run_id": "run-foreign"})
            }
        )

        with self.assertRaises(ActionPipelineError):
            pipeline.run(
                self.context,
                verification,
                evidence,
                understanding=foreign,
                active_run=_active_run(),
                now=NOW,
            )

        self.assertEqual(0, activation.calls)

    def test_handoff_verification_requires_matching_current_understanding(self) -> None:
        verification, evidence = _operator_case()
        activation = _CountingActivation(_activation())
        catalog = default_action_policy_catalog(TENANT)
        pipeline = ActionPipeline(
            proposer=ActionProposer(catalog=catalog),
            engine=DenyByDefaultPolicyEngine(
                deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
                catalog=catalog,
                emergency=StaticEmergencyDeny(),
            ),
            gate=ActionCommitGate(activation=activation),
        )

        outcome = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(IntentId.GREETING, context=self.context),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.NO_ACTION, outcome.disposition)
        self.assertEqual(0, activation.calls)

    def test_preview_rejects_foreign_or_stale_fence_before_proposal(self) -> None:
        verification, evidence = _operator_case()
        activation = _CountingActivation(_activation())
        catalog = default_action_policy_catalog(TENANT)
        pipeline = ActionPipeline(
            proposer=ActionProposer(catalog=catalog),
            engine=DenyByDefaultPolicyEngine(
                deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
                catalog=catalog,
                emergency=StaticEmergencyDeny(),
            ),
            gate=ActionCommitGate(activation=activation),
        )
        fences = (
            _active_run().model_copy(update={"conversation_id": "conversation-other"}),
            _active_run().model_copy(update={"turn_id": "turn-other"}),
            _active_run().model_copy(
                update={"conversation_revision": 5, "turn_high_watermark": 5}
            ),
        )

        for fence in fences:
            with self.subTest(fence=fence), self.assertRaises(ActionPipelineError):
                pipeline.preview(
                    self.context,
                    verification,
                    evidence,
                    understanding=_understanding(
                        IntentId.HUMAN_OPERATOR, context=self.context
                    ),
                    active_run=fence,
                    now=NOW,
                )

        self.assertEqual(0, activation.calls)

    def test_preview_and_live_share_precommit_decision_but_preview_never_commits(self) -> None:
        verification, evidence = _bonus_case()
        activation = _CountingActivation(_activation())
        catalog = default_action_policy_catalog(TENANT)
        pipeline = ActionPipeline(
            proposer=ActionProposer(catalog=catalog),
            engine=DenyByDefaultPolicyEngine(
                deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
                catalog=catalog,
                emergency=StaticEmergencyDeny(),
            ),
            gate=ActionCommitGate(activation=activation),
        )
        understanding = _understanding(context=self.context)

        preview = pipeline.preview(
            self.context,
            verification,
            evidence,
            understanding=understanding,
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPreviewDisposition.AUTHORIZED, preview.disposition)
        self.assertTrue(preview.dry_run)
        self.assertFalse(preview.commit_attempted)
        self.assertFalse(preview.command_prepared)
        self.assertFalse(preview.receipt_created)
        self.assertEqual(0, activation.calls)

        live = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=understanding,
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.ENQUEUED, live.disposition)
        self.assertEqual(1, activation.calls)
        self.assertEqual(preview.proposal, live.proposal)
        self.assertEqual(preview.authorization, live.authorization)

    def test_action_stage_events_carry_bounded_authoritative_references(self) -> None:
        verification, evidence = _operator_case()
        capture = _CaptureExporter()
        logger = logging.getLogger("test.action-pipeline.telemetry")
        logger.handlers[:] = [logging.NullHandler()]
        set_flow_recorder(
            FlowRecorder(
                service="worker",
                environment="test",
                logger=logger,
                exporter=capture,
            )
        )

        outcome = _pipeline().run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.disposition)
        self.assertEqual(
            {event.stage for event in capture.events},
            {"propose", "authorize", "enqueue"},
        )
        recorded = next(
            event
            for event in capture.events
            if event.event == "action.enqueue.outcome"
        )
        self.assertEqual(recorded.verification_ref, verification.meta.artifact_id)
        self.assertEqual(
            recorded.verdict_refs,
            tuple(item.meta.artifact_id for item in verification.intent_results),
        )
        self.assertEqual(
            recorded.evidence_refs,
            tuple(item.meta.artifact_id for item in evidence),
        )
        self.assertTrue(recorded.policy_refs)
        self.assertNotIn("raw_value", repr(capture.events))
        self.assertNotIn("player", repr(capture.events))
        self.assertIsNotNone(recorded.proposal_id)
        self.assertIsNotNone(recorded.authorization_id)
        self.assertIsNotNone(recorded.command_id)

    def test_the_prepared_command_satisfies_the_full_command_chain(self) -> None:
        verification, evidence = _operator_case()
        pipeline = _pipeline()

        outcome = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            active_run=_active_run(),
            now=NOW,
        )

        assert outcome.proposal is not None and outcome.authorization is not None
        assert outcome.command is not None
        acting = ActionProposer(
            catalog=default_action_policy_catalog(TENANT)
        ).propose(
            self.context,
            verification,
            evidence,
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            now=NOW,
        )
        assert acting.verification is not None
        assert_command_chain(
            self.context,
            acting.verification,
            outcome.proposal,
            outcome.authorization,
            outcome.command,
            evidence,
            NOW,
        )
        assert_authorization_allows(
            self.context,
            outcome.proposal,
            outcome.authorization,
            NOW,
        )

    def test_contextual_history_is_not_added_to_the_acting_command_chain(self) -> None:
        verification, evidence = _operator_case()
        contextual_history = _evidence(IntentId.PROMOTIONS, suffix="-history")

        outcome = _pipeline().run(
            self.context,
            verification,
            (*evidence, contextual_history),
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.disposition)
        self.assertIsNotNone(outcome.command)

    def test_recording_a_bonus_review_needs_no_in_band_approval(self) -> None:
        verification, evidence = _bonus_case()

        outcome = _pipeline().run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(context=self.context),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.disposition)
        assert outcome.command is not None
        self.assertEqual(ActionName.REQUEST_BONUS, outcome.command.action)

    def test_a_high_risk_action_stops_at_approval_required(self) -> None:
        verification, evidence = _bonus_case()
        pipeline = _pipeline(catalog=high_risk_catalog(TENANT))

        outcome = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(context=self.context),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.APPROVAL_REQUIRED, outcome.disposition)
        self.assertEqual("high_risk_requires_human_approval", outcome.reason_code)
        self.assertIsNotNone(outcome.proposal)
        self.assertIsNotNone(outcome.authorization)
        self.assertIsNone(outcome.command)

    def test_a_high_risk_action_prepares_a_command_once_approved(self) -> None:
        verification, evidence = _bonus_case()
        pipeline = _pipeline(catalog=high_risk_catalog(TENANT))
        principal = _principal()

        provisional = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(context=self.context),
            active_run=_active_run(),
            now=NOW,
            approval=_approval(),
            approver_principal=principal,
        )
        assert provisional.authorization is not None

        outcome = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(context=self.context),
            active_run=_active_run(),
            now=NOW,
            approval=_approval(provisional.authorization.to_ref()),
            approver_principal=principal,
        )

        self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.disposition)
        assert outcome.command is not None
        self.assertEqual(ActionName.REQUEST_BONUS, outcome.command.action)

    def test_a_late_fragment_stops_the_action_at_the_commit_boundary(self) -> None:
        verification, evidence = _operator_case()
        pipeline = _pipeline(
            activation=_activation(conversation_revision=5),
        )

        outcome = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.COMMIT_REFUSED, outcome.disposition)
        self.assertEqual("conversation_moved_past_the_turn", outcome.reason_code)

    def test_an_emergency_deny_stops_the_action_before_the_boundary(self) -> None:
        verification, evidence = _operator_case()
        pipeline = _pipeline(
            emergency=StaticEmergencyDeny(
                EmergencyDenyState(tenant_id=TENANT, epoch=3, denies_all_actions=True)
            ),
        )

        outcome = pipeline.run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.DENIED, outcome.disposition)
        self.assertEqual("emergency_deny_is_active", outcome.reason_code)

    def test_a_run_with_no_actionable_intent_prepares_no_command(self) -> None:
        item = _evidence(IntentId.PROMOTIONS)
        verification = _verification(
            (IntentId.PROMOTIONS, VerificationDecision.APPROVED),
            evidence=(item,),
        )

        outcome = _pipeline().run(
            self.context,
            verification,
            (item,),
            understanding=_understanding(IntentId.PROMOTIONS, context=self.context),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.NO_ACTION, outcome.disposition)
        self.assertIsNone(outcome.proposal)
        self.assertIsNone(outcome.command)

    def test_a_verification_from_another_run_is_refused(self) -> None:
        verification, evidence = _operator_case()
        foreign = verification.model_copy(
            update={"meta": verification.meta.model_copy(update={"run_id": "run-2"})}
        )

        with self.assertRaises(ActionPipelineError):
            _pipeline().run(
                self.context,
                foreign,
                evidence,
                understanding=_understanding(
                    IntentId.HUMAN_OPERATOR, context=self.context
                ),
                active_run=_active_run(),
                now=NOW,
            )

    def test_the_command_deadline_never_outlives_the_run(self) -> None:
        verification, evidence = _operator_case()
        context = _context(deadline_seconds=10)

        outcome = _pipeline().run(
            context,
            verification,
            evidence,
            understanding=_understanding(IntentId.HUMAN_OPERATOR, context=context),
            active_run=_active_run(),
            now=NOW,
        )

        assert outcome.command is not None
        self.assertLessEqual(outcome.command.deadline_at, context.deadline_at)


class RunFenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = _context()

    def test_the_pipeline_walks_the_run_status_machine_itself(self) -> None:
        verification, evidence = _operator_case()

        outcome = _pipeline().run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(
                IntentId.HUMAN_OPERATOR, context=self.context
            ),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(RunStatus.COMMAND_READY, outcome.run_fence.status)
        self.assertIsNotNone(outcome.run_fence.action_commit)
        self.assertGreater(outcome.run_fence.run_revision, _active_run().run_revision)

    def test_a_high_risk_run_waits_for_approval_on_its_fence(self) -> None:
        verification, evidence = _bonus_case()

        outcome = _pipeline(catalog=high_risk_catalog(TENANT)).run(
            self.context,
            verification,
            evidence,
            understanding=_understanding(context=self.context),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(RunStatus.AWAITING_APPROVAL, outcome.run_fence.status)
        self.assertIsNone(outcome.run_fence.action_commit)

    def test_a_run_with_no_action_keeps_its_fence_untouched(self) -> None:
        item = _evidence(IntentId.PROMOTIONS)
        verification = _verification(
            (IntentId.PROMOTIONS, VerificationDecision.APPROVED),
            evidence=(item,),
        )

        outcome = _pipeline().run(
            self.context,
            verification,
            (item,),
            understanding=_understanding(IntentId.PROMOTIONS, context=self.context),
            active_run=_active_run(),
            now=NOW,
        )

        self.assertEqual(_active_run(), outcome.run_fence)

    def test_an_unverified_run_cannot_enter_the_action_path(self) -> None:
        verification, evidence = _operator_case()

        for status in (RunStatus.CREATED, RunStatus.RETRIEVING, RunStatus.EVIDENCE_READY):
            with self.subTest(status=status), self.assertRaises(ActionPipelineError):
                _pipeline().run(
                    self.context,
                    verification,
                    evidence,
                    understanding=_understanding(
                        IntentId.HUMAN_OPERATOR, context=self.context
                    ),
                    active_run=_active_run(status=status),
                    now=NOW,
                )


class ActionPipelineContractTests(unittest.TestCase):
    def test_a_no_action_outcome_cannot_carry_a_proposal(self) -> None:
        verification, evidence = _bonus_case()
        proposed = ActionProposer(
            catalog=default_action_policy_catalog(TENANT)
        ).propose(
            _context(),
            verification,
            evidence,
            understanding=_understanding(),
            now=NOW,
        )

        with self.assertRaises(ValidationError):
            ActionPipelineOutcome(
                disposition=ActionPipelineDisposition.NO_ACTION,
                reason_code="verification_did_not_approve",
                tenant_id=TENANT,
                run_id="run-1",
                proposal=proposed.proposal,
            )

    def test_an_enqueued_outcome_requires_its_commit_and_command(self) -> None:
        with self.assertRaises(ValidationError):
            ActionPipelineOutcome(
                disposition=ActionPipelineDisposition.ENQUEUED,
                reason_code="commit_fence_intact",
                tenant_id=TENANT,
                run_id="run-1",
            )


if __name__ == "__main__":
    unittest.main()
