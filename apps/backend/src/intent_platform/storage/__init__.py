"""Tenant-scoped persistence contracts and local MongoDB adapters."""

from .business_codec import (
    business_document_payload,
    conversation_from_document,
    document_from_document,
    message_from_document,
    payout_from_document,
    promotion_from_document,
)
from .business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    PayoutRecord,
    PromotionRecord,
)
from .fixtures import BusinessSeedCatalog, deterministic_business_seed
from .identity import TrustedEmailIdentityResolver, UserIdentityRepository, UserRecord
from .mongo_identity import MongoUserIdentityRepository

__all__ = [
    "BusinessMessageRecord",
    "BusinessSeedCatalog",
    "ConversationRecord",
    "DocumentRecord",
    "MongoUserIdentityRepository",
    "PayoutRecord",
    "PromotionRecord",
    "TrustedEmailIdentityResolver",
    "UserIdentityRepository",
    "UserRecord",
    "business_document_payload",
    "conversation_from_document",
    "deterministic_business_seed",
    "document_from_document",
    "message_from_document",
    "payout_from_document",
    "promotion_from_document",
]
