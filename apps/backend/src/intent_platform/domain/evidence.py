from __future__ import annotations

from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .base import (
    ArtifactModel,
    ArtifactRef,
    JsonScalar,
    OpaqueId,
    UtcDateTime,
    VersionedRef,
)
from .enums import (
    EvidenceAuthority,
    EvidenceCompleteness,
    EvidenceRevisionScope,
    IntentId,
)


class EvidenceFact(ArtifactModel):
    name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")]
    raw_value: JsonScalar
    normalized_value: JsonScalar = None


class EvidenceItem(ArtifactModel):
    evidence_id: OpaqueId
    intent_id: IntentId
    subject_id: OpaqueId
    purpose: Annotated[str, StringConstraints(min_length=1, max_length=240)]
    source_ref: VersionedRef
    revision_scope: EvidenceRevisionScope
    resource_id: OpaqueId
    source_revision: Annotated[int, Field(ge=0)]
    observed_at: UtcDateTime
    fresh_until: UtcDateTime
    authority: EvidenceAuthority
    classification: Annotated[
        str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")
    ]
    facts: Annotated[tuple[EvidenceFact, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_freshness(self) -> "EvidenceItem":
        if self.fresh_until < self.observed_at:
            raise ValueError("fresh_until cannot be before observed_at")
        return self


class EvidenceBundle(ArtifactModel):
    intent_id: IntentId
    evidence_refs: tuple[ArtifactRef, ...]
    completeness: EvidenceCompleteness
    conflict_codes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_completeness(self) -> "EvidenceBundle":
        if self.completeness == EvidenceCompleteness.COMPLETE and not self.evidence_refs:
            raise ValueError("complete Evidence bundle cannot be empty")
        if self.completeness == EvidenceCompleteness.CONFLICTING and not self.conflict_codes:
            raise ValueError("conflicting Evidence requires conflict codes")
        return self
