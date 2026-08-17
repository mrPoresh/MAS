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
from .ingress_codec import (
    assembly_event_from_document,
    binding_from_document,
    candidate_record_from_document,
    ingress_document_payload,
    receipt_from_document,
    turn_snapshot_document_payload,
    turn_snapshot_from_document,
)
from .ingress_models import (
    AssemblySchedulingEvent,
    ConversationBindingRecord,
    InboundPersistRequest,
    IngressPersistResult,
    IngressReceiptRecord,
    TrustedIdentityPin,
    TurnCandidateRecord,
)
from .mongo_identity import MongoUserIdentityRepository
from .mongo_ingress import MongoIngressRepository

__all__ = [
    "BusinessMessageRecord",
    "BusinessSeedCatalog",
    "ConversationRecord",
    "ConversationBindingRecord",
    "DocumentRecord",
    "MongoUserIdentityRepository",
    "MongoIngressRepository",
    "PayoutRecord",
    "PromotionRecord",
    "TrustedEmailIdentityResolver",
    "TrustedIdentityPin",
    "TurnCandidateRecord",
    "UserIdentityRepository",
    "UserRecord",
    "AssemblySchedulingEvent",
    "InboundPersistRequest",
    "IngressPersistResult",
    "IngressReceiptRecord",
    "assembly_event_from_document",
    "binding_from_document",
    "business_document_payload",
    "conversation_from_document",
    "candidate_record_from_document",
    "deterministic_business_seed",
    "document_from_document",
    "message_from_document",
    "payout_from_document",
    "promotion_from_document",
    "ingress_document_payload",
    "receipt_from_document",
    "turn_snapshot_document_payload",
    "turn_snapshot_from_document",
]
