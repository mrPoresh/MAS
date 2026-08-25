from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints, field_validator, model_validator

from intent_platform.domain.assembly import ClarificationEpisodeState
from intent_platform.domain.base import (
    ContractModel,
    Fingerprint,
    OpaqueId,
    SchemaVersion,
    UtcDateTime,
)
from intent_platform.domain.enums import ClarificationEpisodeStatus
from intent_platform.storage.identity import RoleCode

CountryCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
LanguageCode = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$"),
]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
RawStatus = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
]
SafeReasonCode = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,119}$"),
]
DisplayText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000),
]


class PayoutStatusCategory(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    UNKNOWN = "unknown"


class DocumentStatusCategory(StrEnum):
    PENDING = "pending"
    REVIEWING = "reviewing"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


class MessageDirection(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"
    SYSTEM = "system"


class DeliveryProvenance(ContractModel):
    """Exact replay proof attached only to a receipt-backed outbound reply."""

    schema_version: SchemaVersion = "1.0"
    idempotency_key: OpaqueId
    content_fingerprint: Fingerprint
    minimum_conversation_revision: Annotated[int, Field(ge=1)]
    before_conversation_revision: Annotated[int, Field(ge=1)]
    after_conversation_revision: Annotated[int, Field(ge=2)]

    @model_validator(mode="after")
    def validate_revision_window(self) -> DeliveryProvenance:
        if self.before_conversation_revision < self.minimum_conversation_revision:
            raise ValueError("delivery cannot precede its minimum conversation revision")
        if self.after_conversation_revision != self.before_conversation_revision + 1:
            raise ValueError("delivery provenance must attest exactly one appended message")
        return self


class SafeStatusReason(ContractModel):
    """A deliberately curated explanation that is safe to show to a user."""

    code: SafeReasonCode
    message: DisplayText

    @field_validator("message")
    @classmethod
    def reject_control_characters(cls, value: str) -> str:
        if any(ord(character) < 32 for character in value):
            raise ValueError("safe reason cannot contain control characters")
        return value


class PromotionPresentation(ContractModel):
    language: LanguageCode
    name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=160),
    ]
    description: DisplayText


class PromotionRecord(ContractModel):
    tenant_id: OpaqueId
    promotion_id: OpaqueId
    eligible_countries: Annotated[tuple[CountryCode, ...], Field(min_length=1)]
    presentations: Annotated[tuple[PromotionPresentation, ...], Field(min_length=1)]
    enabled: bool = True
    active_from: UtcDateTime
    active_until: UtcDateTime | None = None
    revision: Annotated[int, Field(ge=1)] = 1

    @model_validator(mode="after")
    def validate_eligibility_and_presentations(self) -> PromotionRecord:
        if len(self.eligible_countries) != len(set(self.eligible_countries)):
            raise ValueError("promotion contains duplicate eligible countries")
        languages = tuple(item.language for item in self.presentations)
        if len(languages) != len(set(languages)):
            raise ValueError("promotion contains duplicate presentation languages")
        if self.active_until is not None and self.active_until <= self.active_from:
            raise ValueError("promotion active_until must be after active_from")
        return self

    def presentation_for(
        self,
        *,
        country: CountryCode,
        language: LanguageCode,
        at: datetime,
    ) -> PromotionPresentation | None:
        """Return an exact-language presentation only when every eligibility fence passes."""

        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("at must be timezone-aware")
        observed_at = at.astimezone(UTC)
        if not self.enabled or country not in self.eligible_countries:
            return None
        if observed_at < self.active_from:
            return None
        if self.active_until is not None and observed_at >= self.active_until:
            return None
        return next(
            (item for item in self.presentations if item.language == language),
            None,
        )


class PromotionRecordPage(ContractModel):
    """One stable, tenant-scoped keyset page of promotions for administration."""

    tenant_id: OpaqueId
    items: tuple[PromotionRecord, ...]
    next_after_promotion_id: OpaqueId | None = None

    @model_validator(mode="after")
    def validate_page_scope_and_order(self) -> PromotionRecordPage:
        promotion_ids = tuple(item.promotion_id for item in self.items)
        if any(item.tenant_id != self.tenant_id for item in self.items):
            raise ValueError("promotion page contains a cross-tenant record")
        if len(promotion_ids) != len(set(promotion_ids)):
            raise ValueError("promotion page contains duplicate promotion ids")
        if promotion_ids != tuple(sorted(promotion_ids)):
            raise ValueError("promotion page must be ordered by promotion_id")
        if self.next_after_promotion_id is not None and (
            not self.items or self.next_after_promotion_id != self.items[-1].promotion_id
        ):
            raise ValueError("next cursor must identify the last returned promotion")
        return self


class BonusRecord(ContractModel):
    """Authoritative tenant catalog metadata, never an eligibility grant.

    The record deliberately mirrors the fields covered by the pre-existing
    Mongo indexes.  ``required_roles`` is descriptive policy input: callers
    must not infer ``bonus_eligibility`` from this record without the
    deterministic verifier/policy boundary.
    """

    tenant_id: OpaqueId
    bonus_id: OpaqueId
    country: CountryCode
    required_roles: Annotated[tuple[RoleCode, ...], Field(max_length=32)] = ()
    active: bool = True
    revision: Annotated[int, Field(ge=1)] = 1

    @field_validator("required_roles")
    @classmethod
    def reject_duplicate_required_roles(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("bonus contains duplicate required roles")
        return value


class BonusRecordPage(ContractModel):
    """One stable, tenant-scoped keyset page of bonus catalog records."""

    tenant_id: OpaqueId
    items: tuple[BonusRecord, ...]
    next_after_bonus_id: OpaqueId | None = None

    @model_validator(mode="after")
    def validate_page_scope_and_order(self) -> BonusRecordPage:
        bonus_ids = tuple(item.bonus_id for item in self.items)
        if any(item.tenant_id != self.tenant_id for item in self.items):
            raise ValueError("bonus page contains a cross-tenant record")
        if len(bonus_ids) != len(set(bonus_ids)):
            raise ValueError("bonus page contains duplicate bonus ids")
        if bonus_ids != tuple(sorted(bonus_ids)):
            raise ValueError("bonus page must be ordered by bonus_id")
        if self.next_after_bonus_id is not None and (
            not self.items or self.next_after_bonus_id != self.items[-1].bonus_id
        ):
            raise ValueError("next cursor must identify the last returned bonus")
        return self


class PayoutRecord(ContractModel):
    tenant_id: OpaqueId
    payout_id: OpaqueId
    user_id: OpaqueId
    amount_minor: Annotated[int, Field(ge=1)]
    currency: CurrencyCode
    raw_status: RawStatus
    normalized_category: PayoutStatusCategory
    safe_reason: SafeStatusReason | None = None
    revision: Annotated[int, Field(ge=1)]
    requested_at: UtcDateTime
    updated_at: UtcDateTime

    @model_validator(mode="after")
    def validate_status_and_timestamps(self) -> PayoutRecord:
        from intent_platform.storage.status_mapping import (
            is_allowlisted_payout_reason,
            payout_category_for_raw,
        )

        if self.updated_at < self.requested_at:
            raise ValueError("payout updated_at cannot precede requested_at")
        if self.normalized_category != payout_category_for_raw(self.raw_status):
            raise ValueError("payout normalized category contradicts raw_status")
        if not is_allowlisted_payout_reason(self.normalized_category, self.safe_reason):
            raise ValueError("payout safe reason is not allowlisted for its category")
        return self


class DocumentRecord(ContractModel):
    tenant_id: OpaqueId
    document_id: OpaqueId
    user_id: OpaqueId
    document_type: Annotated[
        str,
        StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{1,63}$"),
    ]
    raw_status: RawStatus
    normalized_category: DocumentStatusCategory
    safe_reason: SafeStatusReason | None = None
    revision: Annotated[int, Field(ge=1)]
    submitted_at: UtcDateTime
    updated_at: UtcDateTime

    @model_validator(mode="after")
    def validate_status_and_timestamps(self) -> DocumentRecord:
        from intent_platform.storage.status_mapping import (
            document_category_for_raw,
            is_allowlisted_document_reason,
        )

        if self.updated_at < self.submitted_at:
            raise ValueError("document updated_at cannot precede submitted_at")
        if self.normalized_category != document_category_for_raw(self.raw_status):
            raise ValueError("document normalized category contradicts raw_status")
        if not is_allowlisted_document_reason(self.normalized_category, self.safe_reason):
            raise ValueError("document safe reason is not allowlisted for its category")
        return self


class ConversationRecord(ContractModel):
    tenant_id: OpaqueId
    conversation_id: OpaqueId
    user_id: OpaqueId
    preferred_language: LanguageCode
    revision: Annotated[int, Field(ge=1)]
    last_message_sequence: Annotated[int, Field(ge=0)] = 0
    delivery_proof_epoch: Annotated[int, Field(ge=0)] = 0
    clarification_episode: ClarificationEpisodeState = Field(
        default_factory=ClarificationEpisodeState
    )
    requires_operator: bool = False
    operator_required_at: UtcDateTime | None = None
    created_at: UtcDateTime
    updated_at: UtcDateTime
    closed_at: UtcDateTime | None = None

    @model_validator(mode="after")
    def validate_lifecycle(self) -> ConversationRecord:
        if self.updated_at < self.created_at:
            raise ValueError("conversation updated_at cannot precede created_at")
        if self.requires_operator != (self.operator_required_at is not None):
            raise ValueError("operator_required_at must match requires_operator")
        if self.operator_required_at is not None and not (
            self.created_at <= self.operator_required_at <= self.updated_at
        ):
            raise ValueError("operator_required_at must be inside the conversation lifetime")
        if self.closed_at is not None and not (
            self.created_at <= self.closed_at <= self.updated_at
        ):
            raise ValueError("closed_at must be inside the conversation lifetime")
        episode = self.clarification_episode
        if (
            episode.last_counted_revision is not None
            and episode.last_counted_revision > self.revision
        ):
            raise ValueError("clarification watermark cannot exceed conversation revision")
        if episode.started_at is not None and not (
            self.created_at <= episode.started_at <= self.updated_at
        ):
            raise ValueError("clarification episode must start inside the conversation lifetime")
        if (
            self.closed_at is not None or self.requires_operator
        ) and episode.status == ClarificationEpisodeStatus.ACTIVE:
            raise ValueError(
                "a closed or operator-owned conversation cannot keep an active "
                "clarification episode"
            )
        return self

    @property
    def clarification_attempts(self) -> int:
        """Compatibility accessor; the nested episode remains authoritative."""

        return self.clarification_episode.consecutive_unresolved_turns


class BusinessMessageRecord(ContractModel):
    tenant_id: OpaqueId
    message_id: OpaqueId
    conversation_id: OpaqueId
    user_id: OpaqueId
    sequence: Annotated[int, Field(ge=1)]
    direction: MessageDirection
    text: Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
    language: LanguageCode
    source_event_id: OpaqueId | None = None
    delivery_provenance: DeliveryProvenance | None = None
    created_at: UtcDateTime

    @model_validator(mode="after")
    def validate_source_identity(self) -> BusinessMessageRecord:
        if self.direction == MessageDirection.INBOUND and self.source_event_id is None:
            raise ValueError("inbound message requires a source_event_id")
        if (
            self.delivery_provenance is not None
            and self.direction != MessageDirection.OUTBOUND
        ):
            raise ValueError("delivery provenance belongs only to outbound messages")
        return self
