from __future__ import annotations

import unittest
from datetime import timedelta

from intent_platform.application.clarification_handoff import (
    CLARIFICATION_HANDOFF_VERIFIER_REF,
    CLARIFICATION_STATE_EVIDENCE_SOURCE_REF,
    ClarificationHandoffMaterial,
    build_clarification_handoff_material,
)
from intent_platform.domain.assembly import (
    ClarificationEpisodeState,
    ClarificationEpisodeTransition,
    commit_clarification_transition,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.context import DependencyLock, RunContext
from intent_platform.domain.enums import (
    ClarificationEpisodeStatus,
    ClarificationQuestionType,
    ClarificationTransitionDisposition,
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
    VerificationDecision,
)
from pydantic import ValidationError

from tests.unit.factories import LOCK, NOW, context


def _lock(
    *,
    pin_source: bool = True,
    pin_verifier: bool = True,
    drift_source: bool = False,
) -> DependencyLock:
    source_refs: tuple[VersionedRef, ...] = ()
    if pin_source:
        source = CLARIFICATION_STATE_EVIDENCE_SOURCE_REF
        if drift_source:
            source = source.model_copy(update={"fingerprint": fingerprint_text("drifted")})
        source_refs = (source,)
    verifier_refs = (CLARIFICATION_HANDOFF_VERIFIER_REF,) if pin_verifier else ()
    return DependencyLock(
        scenario=LOCK.scenario,
        prompt_bundle=LOCK.prompt_bundle,
        model_profile=LOCK.model_profile,
        policies=LOCK.policies,
        tools=LOCK.tools + source_refs,
        verifiers=LOCK.verifiers + verifier_refs,
        authenticators=LOCK.authenticators,
        approval_roles=LOCK.approval_roles,
        actions=LOCK.actions,
        action_bindings=LOCK.action_bindings,
    )


def _context(
    *,
    tenant_id: str = "tenant-a",
    conversation_id: str = "conversation-1",
    turn_id: str = "turn-1",
    conversation_revision: int = 4,
    deadline_delta: timedelta = timedelta(seconds=20),
    pin_source: bool = True,
    pin_verifier: bool = True,
    drift_source: bool = False,
) -> RunContext:
    base = context(tenant_id=tenant_id)
    return RunContext(
        tenant_id=tenant_id,
        subject_id=base.subject_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        turn_fingerprint=base.turn_fingerprint,
        run_id=base.run_id,
        conversation_revision=conversation_revision,
        subject_revision=base.subject_revision,
        scenario_ref=LOCK.scenario,
        dependency_lock=_lock(
            pin_source=pin_source,
            pin_verifier=pin_verifier,
            drift_source=drift_source,
        ),
        limits=base.limits,
        deadline_at=NOW + deadline_delta,
    )


def _transitions(
    *,
    tenant_id: str = "tenant-a",
    conversation_id: str = "conversation-1",
    turn_id: str = "turn-1",
    counted_revision: int = 4,
    started_delta: timedelta = timedelta(seconds=-10),
) -> tuple[
    ClarificationEpisodeTransition,
    ClarificationEpisodeTransition,
    ClarificationEpisodeTransition,
]:
    first_revision = counted_revision - 2
    _, first = commit_clarification_transition(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        turn_id="turn-earlier-1",
        counted_revision=first_revision,
        current=ClarificationEpisodeState(last_counted_revision=first_revision - 1),
        started_at=NOW + started_delta,
    )
    _, second = commit_clarification_transition(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        turn_id="turn-earlier-2",
        counted_revision=first_revision + 1,
        current=first.after,
        started_at=NOW + started_delta,
    )
    _, third = commit_clarification_transition(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        counted_revision=counted_revision,
        current=second.after,
        started_at=NOW + started_delta,
    )
    return first, second, third


class ClarificationHandoffBuilderTests(unittest.TestCase):
    def test_builds_exact_deterministic_handoff_material(self) -> None:
        run_context = _context()
        transition = _transitions()[2]

        material = build_clarification_handoff_material(run_context, transition, NOW)

        evidence = material.evidence
        verification = material.verification
        self.assertEqual(IntentId.HUMAN_OPERATOR, evidence.intent_id)
        self.assertEqual(EvidenceAuthority.DERIVED_DETERMINISTIC, evidence.authority)
        self.assertEqual(EvidenceRevisionScope.CONVERSATION, evidence.revision_scope)
        self.assertEqual(run_context.conversation_id, evidence.resource_id)
        self.assertEqual(run_context.conversation_revision, evidence.source_revision)
        self.assertEqual(CLARIFICATION_STATE_EVIDENCE_SOURCE_REF, evidence.source_ref)
        self.assertGreater(evidence.fresh_until, evidence.observed_at)
        self.assertLessEqual(evidence.fresh_until - evidence.observed_at, timedelta(seconds=30))
        self.assertEqual(
            {
                "clarification.episode_id": transition.after.episode_id,
                "clarification.attempt": 3,
                "clarification.status": "handoff_committed",
                "clarification.counted_revision": run_context.conversation_revision,
            },
            {fact.name: fact.normalized_value for fact in evidence.facts},
        )
        self.assertEqual(CLARIFICATION_HANDOFF_VERIFIER_REF, verification.verifier_ref)
        self.assertEqual(VerificationDecision.APPROVED, verification.aggregate_decision)
        self.assertEqual(1, len(verification.intent_results))
        result = verification.intent_results[0]
        self.assertEqual(IntentId.HUMAN_OPERATOR, result.intent_id)
        self.assertEqual(VerificationDecision.APPROVED, result.decision)
        self.assertEqual(("clarification_attempts_exhausted",), result.reason_codes)
        self.assertEqual((evidence.to_ref(),), result.evidence_refs)
        self.assertFalse(result.action_allowed)

    def test_exact_replay_is_identical(self) -> None:
        run_context = _context()
        transition = _transitions()[2]

        first = build_clarification_handoff_material(run_context, transition, NOW)
        replayed = build_clarification_handoff_material(run_context, transition, NOW)

        self.assertEqual(first, replayed)
        self.assertEqual(first.model_dump(mode="json"), replayed.model_dump(mode="json"))

    def test_freshness_is_bounded_by_the_earlier_run_deadline(self) -> None:
        run_context = _context(deadline_delta=timedelta(seconds=7))

        material = build_clarification_handoff_material(
            run_context,
            _transitions()[2],
            NOW,
        )

        self.assertEqual(run_context.deadline_at, material.evidence.fresh_until)

    def test_rejects_every_transition_scope_mismatch(self) -> None:
        run_context = _context()
        cases = (
            _transitions(tenant_id="tenant-b")[2],
            _transitions(conversation_id="conversation-2")[2],
            _transitions(turn_id="turn-2")[2],
            _transitions(counted_revision=5)[2],
        )

        for transition in cases:
            with (
                self.subTest(transition=transition),
                self.assertRaisesRegex(
                    ValueError,
                    "outside the exact run scope",
                ),
            ):
                build_clarification_handoff_material(run_context, transition, NOW)

    def test_rejects_non_handoff_and_non_third_attempt_transitions(self) -> None:
        first, second, _ = _transitions()
        self.assertEqual(
            ClarificationTransitionDisposition.CLARIFICATION_COMMITTED,
            first.disposition,
        )
        self.assertEqual(ClarificationEpisodeStatus.ACTIVE, second.after.status)

        for transition in (first, second):
            matching_context = _context(
                turn_id=transition.turn_id,
                conversation_revision=transition.counted_revision,
            )
            with (
                self.subTest(attempt=transition.after.consecutive_unresolved_turns),
                self.assertRaisesRegex(ValueError, "not the exact third"),
            ):
                build_clarification_handoff_material(matching_context, transition, NOW)

    def test_rejects_each_forged_third_attempt_drift(self) -> None:
        transition = _transitions()[2]
        before = transition.before
        after = transition.after
        cases = (
            transition.model_copy(
                update={"disposition": ClarificationTransitionDisposition.CLARIFICATION_COMMITTED}
            ),
            transition.model_copy(
                update={
                    "before": before.model_copy(update={"status": ClarificationEpisodeStatus.IDLE})
                }
            ),
            transition.model_copy(
                update={"before": before.model_copy(update={"consecutive_unresolved_turns": 1})}
            ),
            transition.model_copy(
                update={
                    "after": after.model_copy(update={"status": ClarificationEpisodeStatus.ACTIVE})
                }
            ),
            transition.model_copy(
                update={"after": after.model_copy(update={"consecutive_unresolved_turns": 2})}
            ),
            transition.model_copy(
                update={"after": after.model_copy(update={"episode_id": "another-episode"})}
            ),
            transition.model_copy(
                update={"after": after.model_copy(update={"last_counted_revision": 3})}
            ),
            transition.model_copy(
                update={
                    "after": after.model_copy(
                        update={"last_question_type": ClarificationQuestionType.REPHRASE}
                    )
                }
            ),
        )

        for drifted in cases:
            with (
                self.subTest(transition=drifted),
                self.assertRaisesRegex(ValueError, "not the exact third"),
            ):
                build_clarification_handoff_material(_context(), drifted, NOW)

    def test_rejects_unpinned_or_drifted_dependencies(self) -> None:
        transition = _transitions()[2]
        cases = (
            (_context(pin_source=False), "source is not pinned"),
            (_context(drift_source=True), "source is not pinned"),
            (_context(pin_verifier=False), "verifier is not pinned"),
        )

        for run_context, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                build_clarification_handoff_material(run_context, transition, NOW)

    def test_rejects_naive_expired_or_future_episode_time(self) -> None:
        run_context = _context()
        transition = _transitions()[2]
        with self.assertRaises(ValueError):
            build_clarification_handoff_material(
                run_context,
                transition,
                NOW.replace(tzinfo=None),
            )
        with self.assertRaisesRegex(ValueError, "cannot outlive"):
            build_clarification_handoff_material(
                _context(deadline_delta=timedelta(0)),
                transition,
                NOW,
            )
        with self.assertRaisesRegex(ValueError, "ahead of the verifier clock"):
            build_clarification_handoff_material(
                run_context,
                _transitions(started_delta=timedelta(seconds=1))[2],
                NOW,
            )

    def test_requires_strict_input_contracts(self) -> None:
        with self.assertRaises(TypeError):
            build_clarification_handoff_material(
                object(),  # type: ignore[arg-type]
                _transitions()[2],
                NOW,
            )
        with self.assertRaises(TypeError):
            build_clarification_handoff_material(
                _context(),
                object(),  # type: ignore[arg-type]
                NOW,
            )


class ClarificationHandoffMaterialTests(unittest.TestCase):
    def setUp(self) -> None:
        self.material = build_clarification_handoff_material(
            _context(),
            _transitions()[2],
            NOW,
        )

    def test_strict_contract_rejects_extra_fields(self) -> None:
        payload = self.material.model_dump(mode="python")
        payload["unexpected"] = True

        with self.assertRaises(ValidationError):
            ClarificationHandoffMaterial.model_validate(payload)

    def test_exact_validator_rejects_fact_allowlist_or_value_drift(self) -> None:
        facts = self.material.evidence.facts
        renamed = facts[0].model_copy(update={"name": "clarification.other"})
        wrong_attempt = facts[1].model_copy(update={"raw_value": 2, "normalized_value": 2})
        cases = (
            (renamed,) + facts[1:],
            (facts[0], wrong_attempt) + facts[2:],
        )

        for drifted_facts in cases:
            with self.subTest(facts=drifted_facts):
                evidence = self.material.evidence.model_copy(update={"facts": drifted_facts})
                with self.assertRaises(ValidationError):
                    ClarificationHandoffMaterial(
                        verification=self.material.verification,
                        evidence=evidence,
                    )

    def test_exact_validator_rejects_evidence_contract_drift(self) -> None:
        cases = (
            {"authority": EvidenceAuthority.AUTHORITATIVE},
            {"revision_scope": EvidenceRevisionScope.SUBJECT},
            {"fresh_until": NOW + timedelta(seconds=31)},
        )

        for update in cases:
            with self.subTest(update=update):
                evidence = self.material.evidence.model_copy(update=update)
                with self.assertRaises(ValidationError):
                    ClarificationHandoffMaterial(
                        verification=self.material.verification,
                        evidence=evidence,
                    )

    def test_exact_validator_rejects_verification_contract_drift(self) -> None:
        result = self.material.verification.intent_results[0]
        cases = (
            result.model_copy(update={"reason_codes": ("different_reason",)}),
            result.model_copy(update={"action_allowed": True}),
        )

        for drifted_result in cases:
            with self.subTest(result=drifted_result):
                verification = self.material.verification.model_copy(
                    update={"intent_results": (drifted_result,)}
                )
                with self.assertRaises(ValidationError):
                    ClarificationHandoffMaterial(
                        verification=verification,
                        evidence=self.material.evidence,
                    )


if __name__ == "__main__":
    unittest.main()
