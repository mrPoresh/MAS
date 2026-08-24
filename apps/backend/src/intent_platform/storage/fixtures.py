from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from pydantic import Field, model_validator

from intent_platform.domain.base import ContractModel, OpaqueId
from intent_platform.storage.business_models import (
    BonusRecord,
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    MessageDirection,
    PayoutRecord,
    PromotionPresentation,
    PromotionRecord,
)
from intent_platform.storage.identity import UserRecord, normalize_email
from intent_platform.storage.status_mapping import (
    normalize_document_status,
    normalize_payout_status,
)
from intent_platform.storage.tenant import require_tenant_id

SEED_TIME = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


class TenantBusinessSeed(ContractModel):
    tenant_id: OpaqueId
    users: Annotated[tuple[UserRecord, ...], Field(min_length=1)]
    promotions: tuple[PromotionRecord, ...] = ()
    bonuses: tuple[BonusRecord, ...] = ()
    payouts: tuple[PayoutRecord, ...] = ()
    documents: tuple[DocumentRecord, ...] = ()
    conversations: tuple[ConversationRecord, ...] = ()
    messages: tuple[BusinessMessageRecord, ...] = ()

    @model_validator(mode="after")
    def validate_tenant_graph(self) -> TenantBusinessSeed:
        has_cross_tenant_record = (
            any(user.tenant_id != self.tenant_id for user in self.users)
            or any(item.tenant_id != self.tenant_id for item in self.promotions)
            or any(item.tenant_id != self.tenant_id for item in self.bonuses)
            or any(item.tenant_id != self.tenant_id for item in self.payouts)
            or any(item.tenant_id != self.tenant_id for item in self.documents)
            or any(item.tenant_id != self.tenant_id for item in self.conversations)
            or any(item.tenant_id != self.tenant_id for item in self.messages)
        )
        if has_cross_tenant_record:
            raise ValueError("tenant seed cannot contain a cross-tenant record")

        _require_unique("user ids", tuple(user.user_id for user in self.users))
        _require_unique("user emails", tuple(user.email for user in self.users))
        _require_unique(
            "promotion ids",
            tuple(item.promotion_id for item in self.promotions),
        )
        _require_unique("bonus ids", tuple(item.bonus_id for item in self.bonuses))
        _require_unique("payout ids", tuple(item.payout_id for item in self.payouts))
        _require_unique(
            "document ids",
            tuple(item.document_id for item in self.documents),
        )
        _require_unique(
            "conversation ids",
            tuple(item.conversation_id for item in self.conversations),
        )
        _require_unique("message ids", tuple(item.message_id for item in self.messages))

        user_ids = {user.user_id for user in self.users}
        has_unknown_user = (
            any(item.user_id not in user_ids for item in self.payouts)
            or any(item.user_id not in user_ids for item in self.documents)
            or any(item.user_id not in user_ids for item in self.conversations)
            or any(item.user_id not in user_ids for item in self.messages)
        )
        if has_unknown_user:
            raise ValueError("tenant seed contains a record for an unknown user")

        conversations = {item.conversation_id: item for item in self.conversations}
        for message in self.messages:
            conversation = conversations.get(message.conversation_id)
            if conversation is None:
                raise ValueError("tenant seed message references an unknown conversation")
            if message.user_id != conversation.user_id:
                raise ValueError("tenant seed message user does not match conversation")

        for conversation in self.conversations:
            sequences = tuple(
                message.sequence
                for message in self.messages
                if message.conversation_id == conversation.conversation_id
            )
            expected = tuple(range(1, conversation.last_message_sequence + 1))
            if tuple(sorted(sequences)) != expected:
                raise ValueError(
                    "tenant seed messages must be contiguous through last_message_sequence"
                )
        return self


class BusinessSeedCatalog(ContractModel):
    tenants: Annotated[tuple[TenantBusinessSeed, ...], Field(min_length=2)]

    @model_validator(mode="after")
    def reject_duplicate_tenants(self) -> BusinessSeedCatalog:
        tenant_ids = tuple(item.tenant_id for item in self.tenants)
        _require_unique("tenant ids", tenant_ids)
        return self

    def user_for_email(self, *, tenant_id: str, email: str) -> UserRecord | None:
        """Resolve the compound tenant/email key; email alone is intentionally insufficient."""

        scoped_tenant_id = require_tenant_id(tenant_id)
        normalized_email = normalize_email(email)
        tenant = next(
            (item for item in self.tenants if item.tenant_id == scoped_tenant_id),
            None,
        )
        if tenant is None:
            return None
        return next((user for user in tenant.users if user.email == normalized_email), None)


def deterministic_business_seed() -> BusinessSeedCatalog:
    """Return stable, provider-neutral fixtures with deliberately colliding local IDs."""

    payout_a = normalize_payout_status(
        "CANCELED",
        raw_reason="payment_method_unavailable",
    )
    payout_b = normalize_payout_status("processing")
    document_a = normalize_document_status("declined", raw_reason="blurry_image")
    document_b = normalize_document_status("verified")

    tenant_a_user = UserRecord(
        tenant_id="tenant-a",
        user_id="user-shared",
        email="shared@example.test",
        country="PL",
        roles=("vip",),
        turnover=Decimal("2500.00"),
        total_deposit=Decimal("500.00"),
        revision=7,
        created_at=SEED_TIME - timedelta(days=90),
        updated_at=SEED_TIME,
    )
    tenant_b_user = UserRecord(
        tenant_id="tenant-b",
        user_id="user-shared",
        email="shared@example.test",
        country="DE",
        roles=("bonus_blocked",),
        turnover=Decimal("100.00"),
        total_deposit=Decimal("20.00"),
        revision=3,
        created_at=SEED_TIME - timedelta(days=30),
        updated_at=SEED_TIME,
    )

    tenant_a = TenantBusinessSeed(
        tenant_id="tenant-a",
        users=(tenant_a_user,),
        promotions=(
            PromotionRecord(
                tenant_id="tenant-a",
                promotion_id="welcome",
                eligible_countries=("PL",),
                presentations=(
                    PromotionPresentation(
                        language="pl",
                        name="Promocja powitalna",
                        description="Oferta powitalna dla graczy z Polski.",
                    ),
                ),
                active_from=SEED_TIME - timedelta(days=1),
                active_until=SEED_TIME + timedelta(days=30),
                revision=2,
            ),
        ),
        bonuses=(
            BonusRecord(
                tenant_id="tenant-a",
                bonus_id="welcome-bonus",
                country="PL",
                required_roles=("vip",),
                active=True,
                revision=2,
            ),
        ),
        payouts=(
            PayoutRecord(
                tenant_id="tenant-a",
                payout_id="payout-shared",
                user_id=tenant_a_user.user_id,
                amount_minor=25_000,
                currency="EUR",
                raw_status=payout_a.raw_status,
                normalized_category=payout_a.normalized_category,
                safe_reason=payout_a.safe_reason,
                revision=4,
                requested_at=SEED_TIME - timedelta(days=2),
                updated_at=SEED_TIME - timedelta(days=1),
            ),
        ),
        documents=(
            DocumentRecord(
                tenant_id="tenant-a",
                document_id="document-shared",
                user_id=tenant_a_user.user_id,
                document_type="identity",
                raw_status=document_a.raw_status,
                normalized_category=document_a.normalized_category,
                safe_reason=document_a.safe_reason,
                revision=2,
                submitted_at=SEED_TIME - timedelta(days=3),
                updated_at=SEED_TIME - timedelta(days=1),
            ),
        ),
        conversations=(
            ConversationRecord(
                tenant_id="tenant-a",
                conversation_id="conversation-shared",
                user_id=tenant_a_user.user_id,
                preferred_language="pl",
                revision=1,
                last_message_sequence=1,
                created_at=SEED_TIME - timedelta(minutes=5),
                updated_at=SEED_TIME,
            ),
        ),
        messages=(
            BusinessMessageRecord(
                tenant_id="tenant-a",
                message_id="message-shared",
                conversation_id="conversation-shared",
                user_id=tenant_a_user.user_id,
                sequence=1,
                direction=MessageDirection.INBOUND,
                text="Kiedy otrzymam wypłatę?",
                language="pl",
                source_event_id="source-a-1",
                created_at=SEED_TIME,
            ),
        ),
    )

    tenant_b = TenantBusinessSeed(
        tenant_id="tenant-b",
        users=(tenant_b_user,),
        promotions=(
            PromotionRecord(
                tenant_id="tenant-b",
                promotion_id="welcome",
                eligible_countries=("DE",),
                presentations=(
                    PromotionPresentation(
                        language="de",
                        name="Willkommensaktion",
                        description="Ein Willkommensangebot für Spieler aus Deutschland.",
                    ),
                ),
                active_from=SEED_TIME - timedelta(days=1),
                active_until=SEED_TIME + timedelta(days=30),
                revision=2,
            ),
        ),
        bonuses=(
            BonusRecord(
                tenant_id="tenant-b",
                bonus_id="welcome-bonus",
                country="DE",
                required_roles=(),
                active=True,
                revision=2,
            ),
        ),
        payouts=(
            PayoutRecord(
                tenant_id="tenant-b",
                payout_id="payout-shared",
                user_id=tenant_b_user.user_id,
                amount_minor=15_000,
                currency="EUR",
                raw_status=payout_b.raw_status,
                normalized_category=payout_b.normalized_category,
                safe_reason=payout_b.safe_reason,
                revision=2,
                requested_at=SEED_TIME - timedelta(hours=4),
                updated_at=SEED_TIME - timedelta(hours=1),
            ),
        ),
        documents=(
            DocumentRecord(
                tenant_id="tenant-b",
                document_id="document-shared",
                user_id=tenant_b_user.user_id,
                document_type="identity",
                raw_status=document_b.raw_status,
                normalized_category=document_b.normalized_category,
                safe_reason=document_b.safe_reason,
                revision=3,
                submitted_at=SEED_TIME - timedelta(days=5),
                updated_at=SEED_TIME - timedelta(days=4),
            ),
        ),
        conversations=(
            ConversationRecord(
                tenant_id="tenant-b",
                conversation_id="conversation-shared",
                user_id=tenant_b_user.user_id,
                preferred_language="de",
                revision=1,
                last_message_sequence=1,
                created_at=SEED_TIME - timedelta(minutes=3),
                updated_at=SEED_TIME,
            ),
        ),
        messages=(
            BusinessMessageRecord(
                tenant_id="tenant-b",
                message_id="message-shared",
                conversation_id="conversation-shared",
                user_id=tenant_b_user.user_id,
                sequence=1,
                direction=MessageDirection.INBOUND,
                text="Wann wird meine Auszahlung bearbeitet?",
                language="de",
                source_event_id="source-b-1",
                created_at=SEED_TIME,
            ),
        ),
    )
    return BusinessSeedCatalog(tenants=(tenant_a, tenant_b))


def _require_unique(label: str, values: tuple[str, ...]) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"tenant seed contains duplicate {label}")
