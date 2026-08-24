from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final

from pydantic import TypeAdapter, model_validator

from intent_platform.domain.assembly import ClarificationEpisodeTransition
from intent_platform.domain.base import (
    ArtifactMeta,
    ContractModel,
    UtcDateTime,
    VersionedRef,
    fingerprint_artifact_refs,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    IntentVerification,
    VerificationResult,
)
from intent_platform.domain.enums import (
    ClarificationEpisodeStatus,
    ClarificationQuestionType,
    ClarificationTransitionDisposition,
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
    VerificationDecision,
)
from intent_platform.domain.evidence import EvidenceFact, EvidenceItem

_UTC_DATETIME_ADAPTER = TypeAdapter(UtcDateTime)
_MAXIMUM_FRESHNESS: Final = timedelta(seconds=30)
_REASON_CODE: Final = "clarification_attempts_exhausted"
_PURPOSE: Final = "attest the committed third unresolved clarification for operator handoff"
_CLASSIFICATION: Final = "conversation.clarification_handoff"
_FACT_NAMES: Final = (
    "clarification.episode_id",
    "clarification.attempt",
    "clarification.status",
    "clarification.counted_revision",
)


def _ref(kind: str, definition_id: str, material: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=fingerprint_text(material),
    )


CLARIFICATION_STATE_EVIDENCE_SOURCE_REF = _ref(
    "tool",
    "clarification-episode-state",
    "clarification-episode-state:v1:episode-id,attempt,status,counted-revision",
)
CLARIFICATION_HANDOFF_VERIFIER_REF = _ref(
    "verifier",
    "clarification-handoff",
    "clarification-handoff:v1:exact-third-unresolved-transition",
)


class ClarificationHandoffMaterial(ContractModel):
    """Exact deterministic Evidence and read-only verification for one handoff."""

    verification: VerificationResult
    evidence: EvidenceItem

    @model_validator(mode="after")
    def validate_exact_material(self) -> ClarificationHandoffMaterial:
        evidence = self.evidence
        verification = self.verification
        if (
            evidence.meta.tenant_id != verification.meta.tenant_id
            or evidence.meta.run_id != verification.meta.run_id
            or evidence.meta.created_at != verification.meta.created_at
        ):
            raise ValueError("clarification material artifacts must share scope and time")
        if evidence.evidence_id != evidence.meta.artifact_id:
            raise ValueError("clarification Evidence identity is inconsistent")
        if (
            evidence.intent_id != IntentId.HUMAN_OPERATOR
            or evidence.purpose != _PURPOSE
            or evidence.source_ref != CLARIFICATION_STATE_EVIDENCE_SOURCE_REF
            or evidence.revision_scope != EvidenceRevisionScope.CONVERSATION
            or evidence.authority != EvidenceAuthority.DERIVED_DETERMINISTIC
            or evidence.classification != _CLASSIFICATION
        ):
            raise ValueError("clarification Evidence contract drifted")
        if (
            evidence.observed_at != evidence.meta.created_at
            or evidence.fresh_until <= evidence.observed_at
            or evidence.fresh_until > evidence.observed_at + _MAXIMUM_FRESHNESS
        ):
            raise ValueError("clarification Evidence freshness is invalid")
        _validate_exact_facts(evidence)
        _validate_exact_verification(verification, evidence)
        return self


def build_clarification_handoff_material(
    context: RunContext,
    transition: ClarificationEpisodeTransition,
    now: datetime,
) -> ClarificationHandoffMaterial:
    """Build model-free handoff proof from the exact third-attempt transition."""

    if not isinstance(context, RunContext):
        raise TypeError("context must be a strict RunContext")
    if not isinstance(transition, ClarificationEpisodeTransition):
        raise TypeError("transition must be a strict ClarificationEpisodeTransition")
    observed_at = _UTC_DATETIME_ADAPTER.validate_python(now, strict=True)
    _validate_input(context, transition, observed_at)

    transition_fingerprint = transition.canonical_fingerprint()
    discriminator = "\x1f".join(
        (
            context.tenant_id,
            context.run_id,
            context.turn_id,
            transition_fingerprint,
            observed_at.isoformat(),
        )
    )
    evidence_id = _artifact_id("evidence-clarification-handoff", discriminator)
    evidence_meta = ArtifactMeta(
        artifact_id=evidence_id,
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        created_at=observed_at,
    )
    facts = _build_facts(
        context,
        evidence_id=evidence_id,
        episode_id=_episode_id(transition),
        observed_at=observed_at,
    )
    evidence = EvidenceItem(
        meta=evidence_meta,
        evidence_id=evidence_id,
        intent_id=IntentId.HUMAN_OPERATOR,
        subject_id=context.subject_id,
        purpose=_PURPOSE,
        source_ref=CLARIFICATION_STATE_EVIDENCE_SOURCE_REF,
        revision_scope=EvidenceRevisionScope.CONVERSATION,
        resource_id=context.conversation_id,
        source_revision=context.conversation_revision,
        observed_at=observed_at,
        fresh_until=min(context.deadline_at, observed_at + _MAXIMUM_FRESHNESS),
        authority=EvidenceAuthority.DERIVED_DETERMINISTIC,
        classification=_CLASSIFICATION,
        facts=facts,
    )
    evidence_ref = evidence.to_ref()
    intent_id = _artifact_id("intent-verification-clarification-handoff", evidence_id)
    intent_verification = IntentVerification(
        meta=ArtifactMeta(
            artifact_id=intent_id,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=observed_at,
        ),
        intent_id=IntentId.HUMAN_OPERATOR,
        decision=VerificationDecision.APPROVED,
        reason_codes=(_REASON_CODE,),
        evidence_refs=(evidence_ref,),
        action_allowed=False,
    )
    verification_id = _artifact_id("verification-clarification-handoff", evidence_id)
    verification = VerificationResult(
        meta=ArtifactMeta(
            artifact_id=verification_id,
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=observed_at,
        ),
        verifier_ref=CLARIFICATION_HANDOFF_VERIFIER_REF,
        policy_refs=(),
        intent_results=(intent_verification,),
        aggregate_decision=VerificationDecision.APPROVED,
        evidence_bundle_fingerprint=fingerprint_artifact_refs((evidence_ref,)),
    )
    return ClarificationHandoffMaterial(
        verification=verification,
        evidence=evidence,
    )


def _validate_input(
    context: RunContext,
    transition: ClarificationEpisodeTransition,
    observed_at: datetime,
) -> None:
    if CLARIFICATION_STATE_EVIDENCE_SOURCE_REF not in context.dependency_lock.tools:
        raise ValueError("clarification Evidence source is not pinned")
    if CLARIFICATION_HANDOFF_VERIFIER_REF not in context.dependency_lock.verifiers:
        raise ValueError("clarification handoff verifier is not pinned")
    if observed_at >= context.deadline_at:
        raise ValueError("clarification handoff material cannot outlive the run deadline")
    if (
        transition.tenant_id != context.tenant_id
        or transition.conversation_id != context.conversation_id
        or transition.turn_id != context.turn_id
        or transition.counted_revision != context.conversation_revision
    ):
        raise ValueError("clarification transition is outside the exact run scope")
    before = transition.before
    after = transition.after
    if (
        transition.disposition != ClarificationTransitionDisposition.HANDOFF_COMMITTED
        or before.status != ClarificationEpisodeStatus.ACTIVE
        or before.consecutive_unresolved_turns != 2
        or after.status != ClarificationEpisodeStatus.HANDOFF_COMMITTED
        or after.consecutive_unresolved_turns != 3
        or before.episode_id is None
        or after.episode_id != before.episode_id
        or before.last_counted_revision is None
        or before.last_counted_revision >= context.conversation_revision
        or after.last_counted_revision != context.conversation_revision
        or before.last_question_type != ClarificationQuestionType.SPECIFIC_DETAILS
        or after.last_question_type != ClarificationQuestionType.SPECIFIC_DETAILS
        or before.started_at is None
        or after.started_at != before.started_at
    ):
        raise ValueError("clarification transition is not the exact third unresolved attempt")
    if after.started_at is None or after.started_at > observed_at:
        raise ValueError("clarification episode time is ahead of the verifier clock")


def _build_facts(
    context: RunContext,
    *,
    evidence_id: str,
    episode_id: str,
    observed_at: datetime,
) -> tuple[EvidenceFact, ...]:
    values: tuple[tuple[str, str | int], ...] = (
        (_FACT_NAMES[0], episode_id),
        (_FACT_NAMES[1], 3),
        (_FACT_NAMES[2], ClarificationEpisodeStatus.HANDOFF_COMMITTED.value),
        (_FACT_NAMES[3], context.conversation_revision),
    )
    return tuple(
        EvidenceFact(
            meta=ArtifactMeta(
                artifact_id=_artifact_id("evidence-fact", evidence_id, name),
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                created_at=observed_at,
            ),
            name=name,
            raw_value=value,
            normalized_value=value,
        )
        for name, value in values
    )


def _validate_exact_facts(evidence: EvidenceItem) -> None:
    if tuple(fact.name for fact in evidence.facts) != _FACT_NAMES:
        raise ValueError("clarification Evidence facts are not the exact allowlist")
    values = tuple(fact.raw_value for fact in evidence.facts)
    episode_id, attempt, status, counted_revision = values
    if (
        type(episode_id) is not str
        or not 1 <= len(episode_id.strip()) <= 160
        or episode_id != episode_id.strip()
        or type(attempt) is not int
        or attempt != 3
        or status != ClarificationEpisodeStatus.HANDOFF_COMMITTED.value
        or type(counted_revision) is not int
        or counted_revision != evidence.source_revision
    ):
        raise ValueError("clarification Evidence fact values drifted")
    for fact in evidence.facts:
        if (
            fact.raw_value != fact.normalized_value
            or fact.meta.tenant_id != evidence.meta.tenant_id
            or fact.meta.run_id != evidence.meta.run_id
            or fact.meta.created_at != evidence.observed_at
            or fact.meta.artifact_id
            != _artifact_id("evidence-fact", evidence.evidence_id, fact.name)
        ):
            raise ValueError("clarification Evidence fact provenance drifted")


def _validate_exact_verification(
    verification: VerificationResult,
    evidence: EvidenceItem,
) -> None:
    if (
        verification.verifier_ref != CLARIFICATION_HANDOFF_VERIFIER_REF
        or verification.policy_refs
        or verification.aggregate_decision != VerificationDecision.APPROVED
        or len(verification.intent_results) != 1
        or verification.meta.artifact_id
        != _artifact_id("verification-clarification-handoff", evidence.evidence_id)
    ):
        raise ValueError("clarification VerificationResult contract drifted")
    result = verification.intent_results[0]
    if (
        result.intent_id != IntentId.HUMAN_OPERATOR
        or result.decision != VerificationDecision.APPROVED
        or result.reason_codes != (_REASON_CODE,)
        or result.evidence_refs != (evidence.to_ref(),)
        or result.missing_facts
        or result.conflicting_facts
        or result.action_allowed
        or result.meta.tenant_id != evidence.meta.tenant_id
        or result.meta.run_id != evidence.meta.run_id
        or result.meta.created_at != evidence.observed_at
        or result.meta.artifact_id
        != _artifact_id("intent-verification-clarification-handoff", evidence.evidence_id)
    ):
        raise ValueError("clarification IntentVerification contract drifted")


def _episode_id(transition: ClarificationEpisodeTransition) -> str:
    episode_id = transition.after.episode_id
    if episode_id is None:
        raise ValueError("committed clarification handoff has no episode id")
    return episode_id


def _artifact_id(prefix: str, *parts: str) -> str:
    return prefix + "-" + fingerprint_text("\x1f".join(parts))


__all__ = (
    "CLARIFICATION_HANDOFF_VERIFIER_REF",
    "CLARIFICATION_STATE_EVIDENCE_SOURCE_REF",
    "ClarificationHandoffMaterial",
    "build_clarification_handoff_material",
)
