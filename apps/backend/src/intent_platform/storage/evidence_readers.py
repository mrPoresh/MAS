from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

from intent_platform.domain.base import (
    ArtifactMeta,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import (
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
)
from intent_platform.domain.evidence import EvidenceFact, EvidenceItem
from intent_platform.domain.read_outcomes import (
    AuthoritativeRevision,
    EvidenceFactName,
    EvidenceReadCode,
    EvidenceReadOutcome,
    EvidenceReadStatus,
    evidence_fact_values,
)
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    DocumentStatusCategory,
    LanguageCode,
    PayoutRecord,
    PayoutStatusCategory,
    PromotionRecord,
)
from intent_platform.storage.errors import InvalidLookupKey, RepositoryContractError
from intent_platform.storage.identity import UserIdentityRepository, UserRecord
from intent_platform.storage.tenant import assert_tenant_scope

__all__ = (
    "BusinessReadPort",
    "EvidenceFactName",
    "EvidenceReadCode",
    "EvidenceReadOutcome",
    "EvidenceReadStatus",
    "ScopedEvidenceReader",
    "evidence_fact_values",
)

_LANGUAGE_CODE = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")
_PROFILE_INTENTS = frozenset(
    {
        IntentId.BONUS_ELIGIBILITY,
        IntentId.BONUS_REQUEST,
        IntentId.BONUS_REQUEST_STATUS,
        IntentId.PROMOTIONS,
        IntentId.PAYOUT_STATUS,
        IntentId.DOCUMENT_STATUS,
    }
)
_HISTORY_INTENTS = frozenset(intent for intent in IntentId if intent is not IntentId.UNKNOWN)

_SUBJECT_TTL = timedelta(seconds=30)
_CONVERSATION_TTL = timedelta(seconds=30)
_PAYOUT_TTL = timedelta(seconds=30)
_DOCUMENT_TTL = timedelta(seconds=60)
_CATALOG_TTL = timedelta(minutes=5)

_PROMOTION_LIMIT = 20
_DOCUMENT_LIMIT = 20
_CONVERSATION_LIMIT = 5
_MESSAGE_LIMIT = 10


@runtime_checkable
class BusinessReadPort(Protocol):
    """Provider-neutral, tenant-bound read port for business snapshots."""

    @property
    def tenant_id(self) -> str: ...

    def eligible_promotions(
        self,
        *,
        country: str,
        language: str,
        observed_at: datetime,
        limit: int,
    ) -> tuple[PromotionRecord, ...]: ...

    def latest_payout(self, *, user_id: str) -> PayoutRecord | None: ...

    def document_statuses(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[DocumentRecord, ...]: ...

    def recent_conversations(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[ConversationRecord, ...]: ...

    def messages(
        self,
        *,
        conversation_id: str,
        user_id: str,
        limit: int,
    ) -> tuple[BusinessMessageRecord, ...]: ...


class ScopedEvidenceReader:
    """Convert strict business reads into purpose-bound authoritative Evidence."""

    def __init__(
        self,
        identity_repository: UserIdentityRepository,
        business_reads: BusinessReadPort,
        *,
        source_ref: VersionedRef,
    ) -> None:
        assert_tenant_scope(identity_repository.tenant_id, business_reads.tenant_id)
        if source_ref.kind != "tool":
            raise RepositoryContractError("Evidence source must be a tool reference")
        self._identity_repository = identity_repository
        self._business_reads = business_reads
        self._tenant_id = identity_repository.tenant_id
        self._source_ref = source_ref

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def read_user(
        self,
        context: RunContext,
        *,
        intent_id: IntentId,
        observed_at: datetime,
    ) -> EvidenceReadOutcome:
        purpose = _profile_purpose(intent_id)
        user = self._active_user(context, observed_at)
        facts: list[tuple[str, object, object]] = [
            (EvidenceFactName.ACCOUNT_COUNTRY, user.country, user.country),
            (EvidenceFactName.ACCOUNT_ROLE_COUNT, len(user.roles), len(user.roles)),
            (EvidenceFactName.ACCOUNT_REVISION, user.revision, user.revision),
        ]
        facts.extend(
            (EvidenceFactName.ACCOUNT_ROLE, role, role) for role in sorted(user.roles)
        )
        facts.extend(
            (
                (EvidenceFactName.ACCOUNT_TURNOVER, str(user.turnover), str(user.turnover)),
                (
                    EvidenceFactName.ACCOUNT_TOTAL_DEPOSIT,
                    str(user.total_deposit),
                    str(user.total_deposit),
                ),
                (EvidenceFactName.ACCOUNT_ACTIVE, user.is_active, user.is_active),
            )
        )
        item = self._item(
            context=context,
            intent_id=intent_id,
            purpose=purpose,
            classification="account.profile",
            revision_scope=EvidenceRevisionScope.SUBJECT,
            resource_id=user.user_id,
            source_revision=user.revision,
            observed_at=observed_at,
            ttl=_SUBJECT_TTL,
            facts=tuple(facts),
        )
        return self._outcome(
            context=context,
            intent_id=intent_id,
            purpose=purpose,
            status=EvidenceReadStatus.COMPLETE,
            items=(item,),
        )

    def read_promotions(
        self,
        context: RunContext,
        *,
        language: str,
        observed_at: datetime,
    ) -> EvidenceReadOutcome:
        self._assert_context(context, observed_at)
        exact_language = _require_language(language)
        user = self._active_user(context, observed_at)
        purpose = "read promotions eligible for the exact account country and language"
        records = self._business_reads.eligible_promotions(
            country=user.country,
            language=exact_language,
            observed_at=observed_at,
            limit=_PROMOTION_LIMIT,
        )
        _require_bounded_result(records, _PROMOTION_LIMIT, "promotions")
        items: list[EvidenceItem] = []
        for record in sorted(records, key=lambda item: item.promotion_id):
            self._assert_record_scope(context, record.tenant_id)
            presentation = record.presentation_for(
                country=user.country,
                language=exact_language,
                at=observed_at,
            )
            if presentation is None:
                raise RepositoryContractError(
                    "promotion read returned a record outside exact eligibility"
                )
            items.append(
                self._item(
                    context=context,
                    intent_id=IntentId.PROMOTIONS,
                    purpose=purpose,
                    classification="promotions.available",
                    revision_scope=EvidenceRevisionScope.CATALOG,
                    resource_id=record.promotion_id,
                    source_revision=record.revision,
                    observed_at=observed_at,
                    ttl=_CATALOG_TTL,
                    facts=(
                        (
                            EvidenceFactName.PROMOTION_ID,
                            record.promotion_id,
                            record.promotion_id,
                        ),
                        (EvidenceFactName.PROMOTION_COUNTRY, user.country, user.country),
                        (
                            EvidenceFactName.PROMOTION_LANGUAGE,
                            presentation.language,
                            presentation.language,
                        ),
                        (EvidenceFactName.PROMOTION_NAME, presentation.name, presentation.name),
                        (
                            EvidenceFactName.PROMOTION_DESCRIPTION,
                            presentation.description,
                            presentation.description,
                        ),
                    ),
                )
            )
        if not items:
            return self._outcome(
                context=context,
                intent_id=IntentId.PROMOTIONS,
                purpose=purpose,
                status=EvidenceReadStatus.NO_DATA,
                code=EvidenceReadCode.NO_ELIGIBLE_PROMOTIONS,
            )
        return self._outcome(
            context=context,
            intent_id=IntentId.PROMOTIONS,
            purpose=purpose,
            status=EvidenceReadStatus.COMPLETE,
            items=tuple(items),
        )

    def read_latest_payout(
        self,
        context: RunContext,
        *,
        observed_at: datetime,
    ) -> EvidenceReadOutcome:
        user = self._active_user(context, observed_at)
        purpose = "read the latest payout status for the exact account"
        payout = self._business_reads.latest_payout(user_id=user.user_id)
        if payout is None:
            return self._outcome(
                context=context,
                intent_id=IntentId.PAYOUT_STATUS,
                purpose=purpose,
                status=EvidenceReadStatus.NO_DATA,
                code=EvidenceReadCode.NO_PAYOUT,
            )
        self._assert_owned_record(context, payout.tenant_id, payout.user_id)
        facts: list[tuple[str, object, object]] = [
            (
                EvidenceFactName.PAYOUT_CATEGORY,
                payout.normalized_category.value,
                payout.normalized_category.value,
            ),
            (
                EvidenceFactName.PAYOUT_AMOUNT_MINOR,
                payout.amount_minor,
                payout.amount_minor,
            ),
            (EvidenceFactName.PAYOUT_CURRENCY, payout.currency, payout.currency),
            (
                EvidenceFactName.PAYOUT_REQUESTED_AT,
                payout.requested_at.isoformat(),
                payout.requested_at.isoformat(),
            ),
            (
                EvidenceFactName.PAYOUT_UPDATED_AT,
                payout.updated_at.isoformat(),
                payout.updated_at.isoformat(),
            ),
        ]
        if payout.safe_reason is not None:
            facts.extend(
                (
                    (
                        EvidenceFactName.PAYOUT_SAFE_REASON_CODE,
                        payout.safe_reason.code,
                        payout.safe_reason.code,
                    ),
                    (
                        EvidenceFactName.PAYOUT_SAFE_REASON_MESSAGE,
                        payout.safe_reason.message,
                        payout.safe_reason.message,
                    ),
                )
            )
        item = self._item(
            context=context,
            intent_id=IntentId.PAYOUT_STATUS,
            purpose=purpose,
            classification="payout.status",
            revision_scope=EvidenceRevisionScope.PAYOUT,
            resource_id=payout.payout_id,
            source_revision=payout.revision,
            observed_at=observed_at,
            ttl=_PAYOUT_TTL,
            facts=tuple(facts),
        )
        is_unknown = payout.normalized_category == PayoutStatusCategory.UNKNOWN
        return self._outcome(
            context=context,
            intent_id=IntentId.PAYOUT_STATUS,
            purpose=purpose,
            status=(EvidenceReadStatus.UNKNOWN if is_unknown else EvidenceReadStatus.COMPLETE),
            items=(item,),
            code=(EvidenceReadCode.PAYOUT_STATUS_UNKNOWN if is_unknown else None),
        )

    def read_document_statuses(
        self,
        context: RunContext,
        *,
        observed_at: datetime,
    ) -> EvidenceReadOutcome:
        user = self._active_user(context, observed_at)
        purpose = "read current document statuses for the exact account"
        records = sorted(
            self._business_reads.document_statuses(
                user_id=user.user_id,
                limit=_DOCUMENT_LIMIT,
            ),
            key=lambda item: (-item.updated_at.timestamp(), item.document_type, item.document_id),
        )
        _require_bounded_result(records, _DOCUMENT_LIMIT, "documents")
        if not records:
            return self._outcome(
                context=context,
                intent_id=IntentId.DOCUMENT_STATUS,
                purpose=purpose,
                status=EvidenceReadStatus.NO_DATA,
                code=EvidenceReadCode.NO_DOCUMENTS,
            )
        items: list[EvidenceItem] = []
        has_unknown = False
        for record in records:
            self._assert_owned_record(context, record.tenant_id, record.user_id)
            facts: list[tuple[str, object, object]] = [
                (
                    EvidenceFactName.DOCUMENT_TYPE,
                    record.document_type,
                    record.document_type,
                ),
                (
                    EvidenceFactName.DOCUMENT_CATEGORY,
                    record.normalized_category.value,
                    record.normalized_category.value,
                ),
                (
                    EvidenceFactName.DOCUMENT_SUBMITTED_AT,
                    record.submitted_at.isoformat(),
                    record.submitted_at.isoformat(),
                ),
                (
                    EvidenceFactName.DOCUMENT_UPDATED_AT,
                    record.updated_at.isoformat(),
                    record.updated_at.isoformat(),
                ),
            ]
            if record.safe_reason is not None:
                facts.extend(
                    (
                        (
                            EvidenceFactName.DOCUMENT_SAFE_REASON_CODE,
                            record.safe_reason.code,
                            record.safe_reason.code,
                        ),
                        (
                            EvidenceFactName.DOCUMENT_SAFE_REASON_MESSAGE,
                            record.safe_reason.message,
                            record.safe_reason.message,
                        ),
                    )
                )
            items.append(
                self._item(
                    context=context,
                    intent_id=IntentId.DOCUMENT_STATUS,
                    purpose=purpose,
                    classification="document.status",
                    revision_scope=EvidenceRevisionScope.DOCUMENT,
                    resource_id=record.document_id,
                    source_revision=record.revision,
                    observed_at=observed_at,
                    ttl=_DOCUMENT_TTL,
                    facts=tuple(facts),
                )
            )
            has_unknown = has_unknown or (
                record.normalized_category == DocumentStatusCategory.UNKNOWN
            )
        return self._outcome(
            context=context,
            intent_id=IntentId.DOCUMENT_STATUS,
            purpose=purpose,
            status=(EvidenceReadStatus.UNKNOWN if has_unknown else EvidenceReadStatus.COMPLETE),
            items=tuple(items),
            code=(EvidenceReadCode.DOCUMENT_STATUS_UNKNOWN if has_unknown else None),
        )

    def read_recent_history(
        self,
        context: RunContext,
        *,
        intent_id: IntentId,
        observed_at: datetime,
    ) -> EvidenceReadOutcome:
        if intent_id not in _HISTORY_INTENTS:
            raise RepositoryContractError("recent history requires a supported intent")
        user = self._active_user(context, observed_at)
        purpose = f"read bounded recent conversation context for {intent_id.value}"
        conversations = sorted(
            self._business_reads.recent_conversations(
                user_id=user.user_id,
                limit=_CONVERSATION_LIMIT,
            ),
            key=lambda item: (-item.updated_at.timestamp(), item.conversation_id),
        )
        _require_bounded_result(conversations, _CONVERSATION_LIMIT, "conversations")
        if not conversations:
            return self._outcome(
                context=context,
                intent_id=intent_id,
                purpose=purpose,
                status=EvidenceReadStatus.NO_DATA,
                code=EvidenceReadCode.NO_CONVERSATIONS,
            )
        items: list[EvidenceItem] = []
        for conversation in conversations:
            self._assert_owned_record(context, conversation.tenant_id, conversation.user_id)
            if conversation.conversation_id == context.conversation_id and (
                conversation.revision != context.conversation_revision
            ):
                raise RepositoryContractError("current conversation Evidence revision is stale")
            messages = sorted(
                self._business_reads.messages(
                    conversation_id=conversation.conversation_id,
                    user_id=user.user_id,
                    limit=_MESSAGE_LIMIT,
                ),
                key=lambda item: (item.sequence, item.message_id),
            )
            _require_bounded_result(messages, _MESSAGE_LIMIT, "messages")
            facts: list[tuple[str, object, object]] = [
                (
                    EvidenceFactName.CONVERSATION_ID,
                    conversation.conversation_id,
                    conversation.conversation_id,
                ),
                (
                    EvidenceFactName.CONVERSATION_REVISION,
                    conversation.revision,
                    conversation.revision,
                ),
                (
                    EvidenceFactName.CONVERSATION_PREFERRED_LANGUAGE,
                    conversation.preferred_language,
                    conversation.preferred_language,
                ),
                (
                    EvidenceFactName.CONVERSATION_REQUIRES_OPERATOR,
                    conversation.requires_operator,
                    conversation.requires_operator,
                ),
                (
                    EvidenceFactName.CONVERSATION_LAST_MESSAGE_SEQUENCE,
                    conversation.last_message_sequence,
                    conversation.last_message_sequence,
                ),
                (
                    EvidenceFactName.CONVERSATION_MESSAGE_COUNT,
                    len(messages),
                    len(messages),
                ),
            ]
            for message in messages:
                self._assert_message_scope(context, conversation, message)
                facts.extend(
                    (
                        (
                            EvidenceFactName.MESSAGE_SEQUENCE,
                            message.sequence,
                            message.sequence,
                        ),
                        (
                            EvidenceFactName.MESSAGE_DIRECTION,
                            message.direction.value,
                            message.direction.value,
                        ),
                        (
                            EvidenceFactName.MESSAGE_LANGUAGE,
                            message.language,
                            message.language,
                        ),
                        (EvidenceFactName.MESSAGE_TEXT, message.text, message.text),
                        (
                            EvidenceFactName.MESSAGE_CREATED_AT,
                            message.created_at.isoformat(),
                            message.created_at.isoformat(),
                        ),
                    )
                )
            is_current = conversation.conversation_id == context.conversation_id
            items.append(
                self._item(
                    context=context,
                    intent_id=intent_id,
                    purpose=purpose,
                    classification=(
                        "conversation.current_history"
                        if is_current
                        else "conversation.contextual_history"
                    ),
                    revision_scope=EvidenceRevisionScope.CONVERSATION,
                    resource_id=conversation.conversation_id,
                    source_revision=conversation.revision,
                    observed_at=observed_at,
                    ttl=_CONVERSATION_TTL,
                    facts=tuple(facts),
                )
            )
        return self._outcome(
            context=context,
            intent_id=intent_id,
            purpose=purpose,
            status=EvidenceReadStatus.COMPLETE,
            items=tuple(items),
        )

    def _active_user(self, context: RunContext, observed_at: datetime) -> UserRecord:
        self._assert_context(context, observed_at)
        user = self._identity_repository.get_active_by_id(context.subject_id)
        self._assert_owned_record(context, user.tenant_id, user.user_id)
        if user.revision != context.subject_revision:
            raise RepositoryContractError("subject Evidence revision is stale")
        return user

    def _assert_context(self, context: RunContext, observed_at: datetime) -> None:
        assert_tenant_scope(self._tenant_id, context.tenant_id)
        if self._source_ref not in context.dependency_lock.tools:
            raise RepositoryContractError("Evidence source is not pinned by the run")
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")

    @staticmethod
    def _assert_record_scope(context: RunContext, tenant_id: str) -> None:
        assert_tenant_scope(context.tenant_id, tenant_id)

    @classmethod
    def _assert_owned_record(
        cls,
        context: RunContext,
        tenant_id: str,
        user_id: str,
    ) -> None:
        cls._assert_record_scope(context, tenant_id)
        if user_id != context.subject_id:
            raise RepositoryContractError("business read returned another subject")

    @classmethod
    def _assert_message_scope(
        cls,
        context: RunContext,
        conversation: ConversationRecord,
        message: BusinessMessageRecord,
    ) -> None:
        cls._assert_owned_record(context, message.tenant_id, message.user_id)
        if message.conversation_id != conversation.conversation_id:
            raise RepositoryContractError("message belongs to another conversation")
        if message.sequence > conversation.last_message_sequence:
            raise RepositoryContractError("message exceeds the conversation high watermark")

    def _item(
        self,
        *,
        context: RunContext,
        intent_id: IntentId,
        purpose: str,
        classification: str,
        revision_scope: EvidenceRevisionScope,
        resource_id: str,
        source_revision: int,
        observed_at: datetime,
        ttl: timedelta,
        facts: tuple[tuple[str, object, object], ...],
    ) -> EvidenceItem:
        if not facts:
            raise RepositoryContractError("Evidence item requires at least one fact")
        evidence_id = _stable_id(
            "evidence",
            context.tenant_id,
            context.run_id,
            intent_id.value,
            classification,
            resource_id,
            str(source_revision),
            observed_at.astimezone(UTC).isoformat(),
            self._source_ref.canonical_fingerprint(),
        )
        evidence_facts = tuple(
            EvidenceFact(
                meta=ArtifactMeta(
                    artifact_id=_stable_id(evidence_id, str(index), name),
                    tenant_id=context.tenant_id,
                    run_id=context.run_id,
                    created_at=observed_at,
                ),
                name=name,
                raw_value=_json_scalar(raw_value),
                normalized_value=_json_scalar(normalized_value),
            )
            for index, (name, raw_value, normalized_value) in enumerate(facts, start=1)
        )
        return EvidenceItem(
            meta=ArtifactMeta(
                artifact_id=evidence_id,
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                created_at=observed_at,
            ),
            evidence_id=evidence_id,
            intent_id=intent_id,
            subject_id=context.subject_id,
            purpose=purpose,
            source_ref=self._source_ref,
            revision_scope=revision_scope,
            resource_id=resource_id,
            source_revision=source_revision,
            observed_at=observed_at,
            fresh_until=observed_at + ttl,
            authority=EvidenceAuthority.AUTHORITATIVE,
            classification=classification,
            facts=evidence_facts,
        )

    @staticmethod
    def _outcome(
        *,
        context: RunContext,
        intent_id: IntentId,
        purpose: str,
        status: EvidenceReadStatus,
        items: tuple[EvidenceItem, ...] = (),
        code: EvidenceReadCode | None = None,
    ) -> EvidenceReadOutcome:
        return EvidenceReadOutcome(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            intent_id=intent_id,
            purpose=purpose,
            status=status,
            items=items,
            code=code,
            authoritative_revisions=tuple(
                AuthoritativeRevision(
                    revision_scope=item.revision_scope,
                    resource_id=item.resource_id,
                    source_revision=item.source_revision,
                )
                for item in items
            ),
        )


def _profile_purpose(intent_id: IntentId) -> str:
    if intent_id not in _PROFILE_INTENTS:
        raise RepositoryContractError("account profile read requires a supported intent")
    return f"read authoritative account profile for {intent_id.value}"


def _require_language(value: object) -> LanguageCode:
    if type(value) is not str or _LANGUAGE_CODE.fullmatch(value) is None:
        raise InvalidLookupKey("language")
    return value


def _stable_id(prefix: str, *values: str) -> str:
    return f"{prefix}-{fingerprint_text(chr(31).join(values))[:32]}"


def _require_bounded_result(values: object, limit: int, label: str) -> None:
    if not isinstance(values, (tuple, list)) or len(values) > limit:
        raise RepositoryContractError(f"{label} read exceeded its bounded contract")


def _json_scalar(value: object) -> str | int | float | bool | None:
    if value is None or type(value) in {str, int, float, bool}:
        return value  # type: ignore[return-value]
    raise RepositoryContractError("Evidence fact is not a JSON scalar")
