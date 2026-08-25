from __future__ import annotations

from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from .base import ArtifactModel, ArtifactRef, Fingerprint, JsonScalar, OpaqueId, VersionedRef
from .enums import IntentId, RiskLevel, SemanticStatus


class EntityValue(ArtifactModel):
    name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")]
    value: JsonScalar


class ContextRequest(ArtifactModel):
    request_id: OpaqueId
    intent_id: IntentId
    category: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$")]
    purpose: Annotated[str, StringConstraints(min_length=1, max_length=240)]


class IntentHypothesis(ArtifactModel):
    intent_id: IntentId
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]
    explicit_action_requested: bool = False
    entities: tuple[ArtifactRef, ...] = ()
    missing_fields: tuple[str, ...] = ()
    risk_hints: tuple[RiskLevel, ...] = ()
    source_spans: tuple[str, ...] = ()


class UnderstandingResult(ArtifactModel):
    turn_fingerprint: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    model_input_fingerprint: Fingerprint
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")]
    semantic_status: SemanticStatus
    intents: Annotated[tuple[IntentHypothesis, ...], Field(max_length=3)] = ()
    context_requests: tuple[ContextRequest, ...] = ()
    model_profile_ref: VersionedRef
    prompt_ref: VersionedRef
    model_calls_used: Annotated[int, Field(ge=1, le=2)] = 1

    @model_validator(mode="after")
    def validate_intents(self) -> UnderstandingResult:
        if self.meta.schema_version != "2.0":
            raise ValueError("bound understanding requires schema version 2.0")
        intent_ids = [intent.intent_id for intent in self.intents]
        if len(intent_ids) != len(set(intent_ids)):
            raise ValueError("understanding result cannot repeat an intent")
        if self.semantic_status == SemanticStatus.COMPLETE and not self.intents:
            raise ValueError("complete understanding must contain at least one intent")
        return self
