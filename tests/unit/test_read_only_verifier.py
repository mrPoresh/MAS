from __future__ import annotations

import unittest

from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.domain.base import ArtifactMeta, VersionedRef, fingerprint_text
from intent_platform.domain.enums import (
    EvidenceRevisionScope,
    IntentId,
    SemanticStatus,
    VerificationDecision,
)
from intent_platform.domain.evidence import EvidenceFact
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.invariants import InvariantViolation
from intent_platform.domain.read_outcomes import (
    AuthoritativeRevision,
    AuthoritativeVersionMap,
)
from intent_platform.storage.business_models import PayoutRecord
from intent_platform.storage.evidence_readers import (
    EvidenceFactName,
    EvidenceReadOutcome,
)
from intent_platform.storage.status_mapping import normalize_payout_status

from tests.unit.factories import NOW, POLICY, VERIFIER, meta, ref
from tests.unit.test_evidence_readers import (
    FakeBusinessReadPort,
    reader,
    run_context,
    tenant_a_records,
)


def understanding(
    *intent_ids: IntentId,
    language: str = "pl",
    semantic_status: SemanticStatus = SemanticStatus.COMPLETE,
    missing_fields: tuple[str, ...] = (),
) -> UnderstandingResult:
    active_context = run_context()
    hypotheses = tuple(
        IntentHypothesis(
            meta=meta(f"intent-{index}"),
            intent_id=intent_id,
            confidence=0.95,
            explicit_action_requested=intent_id == IntentId.BONUS_REQUEST,
            missing_fields=missing_fields if index == 1 else (),
        )
        for index, intent_id in enumerate(intent_ids, start=1)
    )
    return UnderstandingResult(
        meta=meta("understanding").model_copy(update={"schema_version": "2.0"}),
        turn_fingerprint=active_context.turn_fingerprint,
        model_input_fingerprint=fingerprint_text("text"),
        language=language,
        semantic_status=semantic_status,
        intents=hypotheses,
        model_profile_ref=active_context.dependency_lock.model_profile,
        prompt_ref=active_context.dependency_lock.prompt_bundle,
    )


def versions(*outcomes: EvidenceReadOutcome) -> AuthoritativeVersionMap:
    active_context = run_context()
    revisions = tuple(
        AuthoritativeRevision(
            revision_scope=item.revision_scope,
            resource_id=item.resource_id,
            source_revision=item.source_revision,
        )
        for outcome in outcomes
        for item in outcome.items
        if not (
            item.revision_scope == EvidenceRevisionScope.SUBJECT
            or (
                item.revision_scope == EvidenceRevisionScope.CONVERSATION
                and item.resource_id == active_context.conversation_id
            )
        )
    )
    return AuthoritativeVersionMap(
        tenant_id=active_context.tenant_id,
        run_id=active_context.run_id,
        revisions=revisions,
    )


def verifier(
    *,
    verifier_ref: VersionedRef = VERIFIER,
    policy_refs: tuple[VersionedRef, ...] = (POLICY,),
) -> DeterministicReadOnlyVerifier:
    return DeterministicReadOnlyVerifier(
        verifier_ref=verifier_ref,
        policy_refs=policy_refs,
    )


class ReadOnlyVerifierTests(unittest.TestCase):
    def test_combines_payout_and_bonus_in_understanding_order_without_action_claim(self) -> None:
        active_reader = reader()
        active_context = run_context()
        payout = active_reader.read_latest_payout(active_context, observed_at=NOW)
        bonus = active_reader.read_user(
            active_context,
            intent_id=IntentId.BONUS_REQUEST,
            observed_at=NOW,
        )

        result = verifier().verify(
            active_context,
            understanding(IntentId.PAYOUT_STATUS, IntentId.BONUS_REQUEST),
            (bonus, payout),
            versions(payout, bonus),
            now=NOW,
        )

        self.assertEqual("pl", result.response.language)
        self.assertEqual(
            (IntentId.PAYOUT_STATUS, IntentId.BONUS_REQUEST),
            tuple(part.intent_id for part in result.response.intent_parts),
        )
        self.assertIn("Najnowszy status wypłaty", result.response.intent_parts[0].text)
        self.assertIn("przyjęty do realizacji", result.response.intent_parts[1].text)
        self.assertNotIn("faktycznym wysłaniu", result.response.intent_parts[0].text)
        self.assertEqual(VerificationDecision.APPROVED, result.response.aggregate_decision)
        self.assertFalse(result.response.partial)
        self.assertFalse(result.response.clarification_required)
        self.assertFalse(result.response.handoff_required)
        self.assertTrue(
            all(not item.action_allowed for item in result.verification.intent_results)
        )
        self.assertTrue(
            all(not part.action_executed for part in result.response.intent_parts)
        )
        self.assertNotEqual(
            result.response.intent_parts[0].evidence_refs,
            result.response.intent_parts[1].evidence_refs,
        )

    def test_a_bare_greeting_is_answered_without_reading_anything(self) -> None:
        active_context = run_context()

        result = verifier().verify(
            active_context,
            understanding(IntentId.GREETING, language="ru"),
            (),
            versions(),
            now=NOW,
        )

        part = result.response.intent_parts[0]
        self.assertEqual(VerificationDecision.APPROVED, result.response.aggregate_decision)
        self.assertEqual(("greeting.acknowledged",), part.reason_codes)
        # A greeting is answered from the turn alone: no authoritative read, so
        # no Evidence, and nothing that could become an action.
        self.assertEqual((), part.evidence_refs)
        self.assertFalse(result.response.clarification_required)
        self.assertFalse(result.response.handoff_required)
        self.assertIn("Здравствуйте", part.text)

    def test_a_greeting_is_answered_in_each_supported_language(self) -> None:
        for language, expected in (
            ("en", "Hello."),
            ("pl", "Cześć."),
            ("de", "Hallo."),
            ("ru", "Здравствуйте."),
        ):
            with self.subTest(language=language):
                result = verifier().verify(
                    run_context(),
                    understanding(IntentId.GREETING, language=language),
                    (),
                    versions(),
                    now=NOW,
                )

                self.assertTrue(
                    result.response.intent_parts[0].text.startswith(expected),
                    result.response.intent_parts[0].text,
                )

    def test_a_greeting_does_not_hold_back_the_intent_beside_it(self) -> None:
        # The aggregate lattice is conservative, so a greeting that asked for
        # clarification would drag "hello, can I get a bonus?" away from the
        # answer the bonus intent has already earned.
        active_reader = reader()
        active_context = run_context()
        bonus = active_reader.read_user(
            active_context,
            intent_id=IntentId.BONUS_REQUEST,
            observed_at=NOW,
        )

        result = verifier().verify(
            active_context,
            understanding(IntentId.GREETING, IntentId.BONUS_REQUEST, language="ru"),
            (bonus,),
            versions(bonus),
            now=NOW,
        )

        self.assertEqual(VerificationDecision.APPROVED, result.response.aggregate_decision)
        self.assertEqual(
            (IntentId.GREETING, IntentId.BONUS_REQUEST),
            tuple(part.intent_id for part in result.response.intent_parts),
        )

    def test_bonus_role_rules_are_deterministic(self) -> None:
        base_user, *_ = tenant_a_records()
        cases = (
            (("vip", "bonus_blocked"), VerificationDecision.INELIGIBLE, "bonus.blocked"),
            (("bonus_req",), VerificationDecision.APPROVED, "bonus.request_in_review"),
            (("vip",), VerificationDecision.APPROVED, "bonus.eligible_request_not_submitted"),
        )
        for roles, expected_decision, expected_reason in cases:
            with self.subTest(roles=roles):
                outcome = reader(user=base_user.model_copy(update={"roles": roles})).read_user(
                    run_context(),
                    intent_id=IntentId.BONUS_REQUEST,
                    observed_at=NOW,
                )
                result = verifier().verify(
                    run_context(),
                    understanding(IntentId.BONUS_REQUEST, language="ru"),
                    (outcome,),
                    versions(outcome),
                    now=NOW,
                )
                part = result.response.intent_parts[0]
                self.assertEqual(expected_decision, part.decision)
                self.assertEqual(expected_reason, part.reason_codes[0])
                self.assertFalse(part.action_executed)

    def test_bonus_request_is_acknowledged_without_claiming_submission(self) -> None:
        active_context = run_context()
        active_reader = reader()
        request_evidence = active_reader.read_user(
            active_context,
            intent_id=IntentId.BONUS_REQUEST,
            observed_at=NOW,
        )
        eligibility_evidence = active_reader.read_user(
            active_context,
            intent_id=IntentId.BONUS_ELIGIBILITY,
            observed_at=NOW,
        )

        request = verifier().verify(
            active_context,
            understanding(IntentId.BONUS_REQUEST, language="ru"),
            (request_evidence,),
            versions(request_evidence),
            now=NOW,
        )
        eligibility = verifier().verify(
            active_context,
            understanding(IntentId.BONUS_ELIGIBILITY, language="ru"),
            (eligibility_evidence,),
            versions(eligibility_evidence),
            now=NOW,
        )

        request_text = request.response.intent_parts[0].text
        eligibility_text = eligibility.response.intent_parts[0].text
        self.assertIn("принята в обработку", request_text)
        self.assertNotIn("отправлена", request_text)
        self.assertIn("можно подготовить", eligibility_text)

    def test_bonus_request_status_is_localized_and_read_only(self) -> None:
        active_context = run_context()
        for language, expected in (
            ("en", "No loyalty bonus request"),
            ("pl", "nie ma obecnie zarejestrowanego wniosku"),
            ("de", "keine Anfrage zum Treuebonus"),
            ("ru", "не зарегистрирована заявка"),
        ):
            with self.subTest(language=language):
                status = reader().read_user(
                    active_context,
                    intent_id=IntentId.BONUS_REQUEST_STATUS,
                    observed_at=NOW,
                )
                result = verifier().verify(
                    active_context,
                    understanding(IntentId.BONUS_REQUEST_STATUS, language=language),
                    (status,),
                    versions(status),
                    now=NOW,
                )

                part = result.response.intent_parts[0]
                self.assertEqual(VerificationDecision.APPROVED, part.decision)
                self.assertEqual(("bonus.request_not_submitted",), part.reason_codes)
                self.assertIn(expected, part.text)
                self.assertFalse(part.action_executed)
                self.assertFalse(result.verification.intent_results[0].action_allowed)

    def test_bonus_request_status_reports_an_existing_pending_request(self) -> None:
        base_user, *_ = tenant_a_records()
        status = reader(
            user=base_user.model_copy(update={"roles": ("bonus_req",)})
        ).read_user(
            run_context(),
            intent_id=IntentId.BONUS_REQUEST_STATUS,
            observed_at=NOW,
        )

        result = verifier().verify(
            run_context(),
            understanding(IntentId.BONUS_REQUEST_STATUS, language="ru"),
            (status,),
            versions(status),
            now=NOW,
        )

        part = result.response.intent_parts[0]
        self.assertEqual(("bonus.request_in_review",), part.reason_codes)
        self.assertIn("уже рассматривается", part.text)

    def test_no_data_and_unknown_status_remain_conservative(self) -> None:
        active_context = run_context()
        user, _, payout, _, _, _ = tenant_a_records()
        no_data = reader(
            port=FakeBusinessReadPort(tenant_id=user.tenant_id)
        ).read_latest_payout(active_context, observed_at=NOW)
        no_data_result = verifier().verify(
            active_context,
            understanding(IntentId.PAYOUT_STATUS),
            (no_data,),
            versions(no_data),
            now=NOW,
        )
        self.assertEqual(
            VerificationDecision.NEEDS_CONTEXT,
            no_data_result.response.intent_parts[0].decision,
        )
        self.assertEqual((), no_data_result.response.intent_parts[0].evidence_refs)

        mapping = normalize_payout_status("provider_status_not_mapped")
        unknown_payout = PayoutRecord(
            **payout.model_dump(
                mode="python",
                exclude={"raw_status", "normalized_category", "safe_reason"},
            ),
            raw_status=mapping.raw_status,
            normalized_category=mapping.normalized_category,
            safe_reason=mapping.safe_reason,
        )
        unknown = reader(
            port=FakeBusinessReadPort(
                tenant_id=user.tenant_id,
                payouts=(unknown_payout,),
            )
        ).read_latest_payout(active_context, observed_at=NOW)
        unknown_result = verifier().verify(
            active_context,
            understanding(IntentId.PAYOUT_STATUS),
            (unknown,),
            versions(unknown),
            now=NOW,
        )
        self.assertEqual(
            VerificationDecision.NEEDS_CONTEXT,
            unknown_result.response.intent_parts[0].decision,
        )
        self.assertEqual(
            (unknown.items[0].to_ref(),),
            unknown_result.response.intent_parts[0].evidence_refs,
        )

    def test_ambiguous_path_needs_no_business_reads(self) -> None:
        ambiguous = verifier().verify(
            run_context(),
            understanding(
                IntentId.BONUS_REQUEST,
                language="de",
                semantic_status=SemanticStatus.AMBIGUOUS,
            ),
            (),
            versions(),
            now=NOW,
        )
        self.assertTrue(ambiguous.response.clarification_required)
        self.assertEqual(
            VerificationDecision.NEEDS_CLARIFICATION,
            ambiguous.response.aggregate_decision,
        )

    def test_operator_path_requires_current_conversation_evidence(self) -> None:
        unavailable = verifier().verify(
            run_context(),
            understanding(IntentId.TECHNICAL_ISSUE, language="ru"),
            (),
            versions(),
            now=NOW,
        )

        self.assertEqual(
            VerificationDecision.NEEDS_CONTEXT,
            unavailable.response.aggregate_decision,
        )
        self.assertFalse(unavailable.response.handoff_required)

        history = reader().read_recent_history(
            run_context(),
            intent_id=IntentId.TECHNICAL_ISSUE,
            observed_at=NOW,
        )
        handoff = verifier().verify(
            run_context(),
            understanding(IntentId.TECHNICAL_ISSUE, language="ru"),
            (history,),
            versions(history),
            now=NOW,
        )

        self.assertEqual(
            VerificationDecision.APPROVED,
            handoff.response.aggregate_decision,
        )
        self.assertTrue(handoff.response.handoff_required)
        self.assertIn("оператор", handoff.response.text)
        self.assertEqual(
            (history.items[0].to_ref(),),
            handoff.verification.intent_results[0].evidence_refs,
        )

    def test_rejects_wrong_intent_unpinned_source_and_stale_evidence(self) -> None:
        outcome = reader().read_user(
            run_context(),
            intent_id=IntentId.BONUS_REQUEST,
            observed_at=NOW,
        )
        with self.assertRaises(InvariantViolation):
            verifier().verify(
                run_context(),
                understanding(IntentId.PAYOUT_STATUS),
                (outcome,),
                versions(outcome),
                now=NOW,
            )

        unpinned_item = outcome.items[0].model_copy(
            update={"source_ref": ref("tool", "attacker-tool")}
        )
        unpinned = outcome.model_copy(update={"items": (unpinned_item,)})
        with self.assertRaises(InvariantViolation):
            verifier().verify(
                run_context(),
                understanding(IntentId.BONUS_REQUEST),
                (unpinned,),
                versions(unpinned),
                now=NOW,
            )

        stale_item = outcome.items[0].model_copy(update={"fresh_until": NOW})
        stale = outcome.model_copy(update={"items": (stale_item,)})
        with self.assertRaises(InvariantViolation):
            verifier().verify(
                run_context(),
                understanding(IntentId.BONUS_REQUEST),
                (stale,),
                versions(stale),
                now=NOW.replace(microsecond=1),
            )

    def test_rejects_wrong_authoritative_revision_and_mixed_fact_contract(self) -> None:
        payout = reader().read_latest_payout(run_context(), observed_at=NOW)
        item = payout.items[0]
        wrong_versions = AuthoritativeVersionMap(
            tenant_id=run_context().tenant_id,
            run_id=run_context().run_id,
            revisions=(
                AuthoritativeRevision(
                    revision_scope=item.revision_scope,
                    resource_id=item.resource_id,
                    source_revision=item.source_revision + 1,
                ),
            ),
        )
        with self.assertRaises(InvariantViolation):
            verifier().verify(
                run_context(),
                understanding(IntentId.PAYOUT_STATUS),
                (payout,),
                wrong_versions,
                now=NOW,
            )

        foreign_fact = EvidenceFact(
            meta=ArtifactMeta(
                artifact_id="foreign-fact",
                tenant_id=run_context().tenant_id,
                run_id=run_context().run_id,
                created_at=NOW,
            ),
            name=EvidenceFactName.PROMOTION_NAME,
            raw_value="injected",
            normalized_value="injected",
        )
        mixed_item = item.model_copy(update={"facts": (*item.facts, foreign_fact)})
        mixed = payout.model_copy(update={"items": (mixed_item,)})
        with self.assertRaises(InvariantViolation):
            verifier().verify(
                run_context(),
                understanding(IntentId.PAYOUT_STATUS),
                (mixed,),
                versions(mixed),
                now=NOW,
            )

    def test_requires_pinned_verifier_and_policy(self) -> None:
        understood = understanding(IntentId.HUMAN_OPERATOR)
        with self.assertRaises(InvariantViolation):
            verifier(verifier_ref=ref("verifier", "untrusted")).verify(
                run_context(),
                understood,
                (),
                versions(),
                now=NOW,
            )
        with self.assertRaises(InvariantViolation):
            verifier(policy_refs=(ref("policy", "untrusted"),)).verify(
                run_context(),
                understood,
                (),
                versions(),
                now=NOW,
            )


if __name__ == "__main__":
    unittest.main()
