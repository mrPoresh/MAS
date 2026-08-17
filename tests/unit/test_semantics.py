from __future__ import annotations

import unittest
from datetime import timedelta

from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.enums import (
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
    RiskLevel,
    SemanticStatus,
)
from intent_platform.domain.evidence import EvidenceFact, EvidenceItem
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_evidence_scope,
    assert_understanding_budget,
)
from pydantic import ValidationError

from tests.unit.factories import MODEL, NOW, PROMPT, TOOL, context, meta, ref


def hypothesis(intent_id: IntentId, index: int) -> IntentHypothesis:
    return IntentHypothesis(
        meta=meta(f"intent-{index}"),
        intent_id=intent_id,
        confidence=0.9,
        risk_hints=(RiskLevel.LOW,),
    )


class UnderstandingContractTests(unittest.TestCase):
    def test_three_intents_and_two_model_calls_are_the_ceiling(self) -> None:
        result = UnderstandingResult(
            meta=meta("understanding"),
            turn_fingerprint=fingerprint_text("turn"),
            language="ru",
            semantic_status=SemanticStatus.COMPLETE,
            intents=(
                hypothesis(IntentId.PAYOUT_STATUS, 1),
                hypothesis(IntentId.BONUS_REQUEST, 2),
                hypothesis(IntentId.PROMOTIONS, 3),
            ),
            model_profile_ref=MODEL,
            prompt_ref=PROMPT,
            model_calls_used=2,
        )
        assert_understanding_budget(context(), result)

    def test_four_intents_are_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            UnderstandingResult(
                meta=meta("understanding"),
                turn_fingerprint=fingerprint_text("turn"),
                language="ru",
                semantic_status=SemanticStatus.COMPLETE,
                intents=(
                    hypothesis(IntentId.PAYOUT_STATUS, 1),
                    hypothesis(IntentId.BONUS_REQUEST, 2),
                    hypothesis(IntentId.PROMOTIONS, 3),
                    hypothesis(IntentId.DOCUMENT_STATUS, 4),
                ),
                model_profile_ref=MODEL,
                prompt_ref=PROMPT,
                model_calls_used=2,
            )

    def test_complete_understanding_requires_an_intent(self) -> None:
        with self.assertRaises(ValidationError):
            UnderstandingResult(
                meta=meta("understanding"),
                turn_fingerprint=fingerprint_text("turn"),
                language="ru",
                semantic_status=SemanticStatus.COMPLETE,
                model_profile_ref=MODEL,
                prompt_ref=PROMPT,
            )

    def test_unpinned_prompt_is_rejected(self) -> None:
        result = UnderstandingResult(
            meta=meta("understanding"),
            turn_fingerprint=fingerprint_text("turn"),
            language="ru",
            semantic_status=SemanticStatus.COMPLETE,
            intents=(hypothesis(IntentId.PROMOTIONS, 1),),
            model_profile_ref=MODEL,
            prompt_ref=ref("prompt", "tampered"),
        )
        with self.assertRaises(InvariantViolation):
            assert_understanding_budget(context(), result)

    def test_unpinned_model_and_wrong_turn_are_rejected(self) -> None:
        result = UnderstandingResult(
            meta=meta("understanding"),
            turn_fingerprint=fingerprint_text("other-turn"),
            language="ru",
            semantic_status=SemanticStatus.COMPLETE,
            intents=(hypothesis(IntentId.PROMOTIONS, 1),),
            model_profile_ref=ref("model", "other-model"),
            prompt_ref=PROMPT,
        )
        with self.assertRaises(InvariantViolation):
            assert_understanding_budget(context(), result)


class EvidenceBoundaryTests(unittest.TestCase):
    def test_cross_tenant_evidence_is_rejected(self) -> None:
        fact = EvidenceFact(
            meta=meta("fact", tenant_id="tenant-b"),
            name="role",
            raw_value="bonus_req",
            normalized_value="bonus_req",
        )
        evidence = EvidenceItem(
            meta=meta("evidence", tenant_id="tenant-b"),
            evidence_id="evidence-1",
            intent_id=IntentId.BONUS_REQUEST,
            subject_id="user-1",
            purpose="check current loyalty bonus role",
            source_ref=TOOL,
            revision_scope=EvidenceRevisionScope.SUBJECT,
            resource_id="user-1",
            source_revision=7,
            observed_at=NOW,
            fresh_until=NOW + timedelta(seconds=30),
            authority=EvidenceAuthority.AUTHORITATIVE,
            classification="account.roles",
            facts=(fact,),
        )
        with self.assertRaises(InvariantViolation):
            assert_evidence_scope(context(), evidence, NOW)

    def test_wrong_subject_evidence_is_rejected(self) -> None:
        fact = EvidenceFact(
            meta=meta("fact"),
            name="status",
            raw_value="pending",
            normalized_value="pending",
        )
        evidence = EvidenceItem(
            meta=meta("evidence"),
            evidence_id="evidence-1",
            intent_id=IntentId.PAYOUT_STATUS,
            subject_id="user-2",
            purpose="read payout status",
            source_ref=TOOL,
            revision_scope=EvidenceRevisionScope.PAYOUT,
            resource_id="payout-1",
            source_revision=1,
            observed_at=NOW,
            fresh_until=NOW + timedelta(seconds=30),
            authority=EvidenceAuthority.AUTHORITATIVE,
            classification="payout.status",
            facts=(fact,),
        )
        with self.assertRaises(InvariantViolation):
            assert_evidence_scope(context(), evidence, NOW)

    def test_expired_evidence_is_rejected(self) -> None:
        fact = EvidenceFact(
            meta=meta("expired-fact"),
            name="status",
            raw_value="pending",
            normalized_value="pending",
        )
        evidence = EvidenceItem(
            meta=meta("expired-evidence"),
            evidence_id="expired-evidence",
            intent_id=IntentId.PAYOUT_STATUS,
            subject_id="user-1",
            purpose="read payout status",
            source_ref=TOOL,
            revision_scope=EvidenceRevisionScope.PAYOUT,
            resource_id="payout-1",
            source_revision=1,
            observed_at=NOW - timedelta(seconds=10),
            fresh_until=NOW - timedelta(seconds=1),
            authority=EvidenceAuthority.AUTHORITATIVE,
            classification="payout.status",
            facts=(fact,),
        )
        with self.assertRaises(InvariantViolation):
            assert_evidence_scope(context(), evidence, NOW)

    def test_unpinned_evidence_source_is_rejected(self) -> None:
        fact = EvidenceFact(
            meta=meta("unpinned-fact"),
            name="status",
            raw_value="pending",
            normalized_value="pending",
        )
        evidence = EvidenceItem(
            meta=meta("unpinned-evidence"),
            evidence_id="unpinned-evidence",
            intent_id=IntentId.PAYOUT_STATUS,
            subject_id="user-1",
            purpose="read payout status",
            source_ref=ref("tool", "unpublished-tool"),
            revision_scope=EvidenceRevisionScope.PAYOUT,
            resource_id="payout-1",
            source_revision=1,
            observed_at=NOW,
            fresh_until=NOW + timedelta(seconds=30),
            authority=EvidenceAuthority.AUTHORITATIVE,
            classification="payout.status",
            facts=(fact,),
        )
        with self.assertRaises(InvariantViolation):
            assert_evidence_scope(context(), evidence, NOW)

    def test_read_only_evidence_requires_a_bounded_freshness_window(self) -> None:
        fact = EvidenceFact(
            meta=meta("bounded-fact"),
            name="status",
            raw_value="pending",
            normalized_value="pending",
        )
        evidence = EvidenceItem(
            meta=meta("bounded-evidence"),
            evidence_id="bounded-evidence",
            intent_id=IntentId.PAYOUT_STATUS,
            subject_id="user-1",
            purpose="read payout status",
            source_ref=TOOL,
            revision_scope=EvidenceRevisionScope.PAYOUT,
            resource_id="payout-1",
            source_revision=1,
            observed_at=NOW,
            fresh_until=NOW + timedelta(seconds=30),
            authority=EvidenceAuthority.AUTHORITATIVE,
            classification="payout.status",
            facts=(fact,),
        )
        without_ttl = evidence.model_copy(update={"fresh_until": None})
        with self.assertRaises(InvariantViolation):
            assert_evidence_scope(context(), without_ttl, NOW)
        excessive_ttl = evidence.model_copy(
            update={"fresh_until": NOW + timedelta(days=365)}
        )
        with self.assertRaises(InvariantViolation):
            assert_evidence_scope(context(), excessive_ttl, NOW)


if __name__ == "__main__":
    unittest.main()
