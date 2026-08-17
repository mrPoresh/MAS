from __future__ import annotations

import unittest
from collections.abc import Mapping
from datetime import datetime, timedelta

from intent_platform.domain.base import VersionedRef
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import (
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
)
from intent_platform.domain.invariants import InvariantViolation, assert_evidence_scope
from intent_platform.storage.business_codec import business_document_payload
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    MessageDirection,
    PayoutRecord,
    PromotionRecord,
)
from intent_platform.storage.errors import (
    InvalidLookupKey,
    RepositoryContractError,
    TenantScopeMismatch,
    UserNotFound,
)
from intent_platform.storage.evidence_readers import (
    EvidenceFactName,
    EvidenceReadCode,
    EvidenceReadStatus,
    ScopedEvidenceReader,
    evidence_fact_values,
)
from intent_platform.storage.fixtures import (
    SEED_TIME,
    deterministic_business_seed,
)
from intent_platform.storage.identity import UserRecord, normalize_email
from intent_platform.storage.mongo_business_reads import MongoBusinessReadRepository
from intent_platform.storage.status_mapping import (
    normalize_document_status,
    normalize_payout_status,
)

from tests.unit.factories import NOW, TOOL, context, ref


class FakeIdentityRepository:
    def __init__(self, user: UserRecord, *, tenant_id: str | None = None) -> None:
        self._user = user
        self._tenant_id = tenant_id or user.tenant_id

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def create(self, user: UserRecord) -> UserRecord:
        raise NotImplementedError

    def get_active_by_id(self, user_id: str) -> UserRecord:
        if user_id != self._user.user_id:
            raise UserNotFound(self._tenant_id, "user_id", user_id)
        return self._user

    def get_active_by_email(self, email: str) -> UserRecord:
        if normalize_email(email) != self._user.email:
            raise UserNotFound(self._tenant_id, "email", email)
        return self._user


class FakeBusinessReadPort:
    def __init__(
        self,
        *,
        tenant_id: str,
        promotions: tuple[PromotionRecord, ...] = (),
        payouts: tuple[PayoutRecord, ...] = (),
        documents: tuple[DocumentRecord, ...] = (),
        conversations: tuple[ConversationRecord, ...] = (),
        messages: tuple[BusinessMessageRecord, ...] = (),
    ) -> None:
        self._tenant_id = tenant_id
        self.promotions = promotions
        self.payouts = payouts
        self.documents = documents
        self.conversations = conversations
        self.message_records = messages
        self.promotion_calls: list[tuple[str, str, int]] = []

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def eligible_promotions(
        self,
        *,
        country: str,
        language: str,
        observed_at: datetime,
        limit: int,
    ) -> tuple[PromotionRecord, ...]:
        self.promotion_calls.append((country, language, limit))
        return tuple(
            record
            for record in self.promotions
            if record.presentation_for(
                country=country,
                language=language,
                at=observed_at,
            )
            is not None
        )[:limit]

    def latest_payout(self, *, user_id: str) -> PayoutRecord | None:
        candidates = sorted(
            (item for item in self.payouts if item.user_id == user_id),
            key=lambda item: (-item.requested_at.timestamp(), item.payout_id),
        )
        return candidates[0] if candidates else None

    def document_statuses(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[DocumentRecord, ...]:
        return tuple(item for item in self.documents if item.user_id == user_id)[:limit]

    def recent_conversations(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[ConversationRecord, ...]:
        return tuple(item for item in self.conversations if item.user_id == user_id)[:limit]

    def messages(
        self,
        *,
        conversation_id: str,
        user_id: str,
        limit: int,
    ) -> tuple[BusinessMessageRecord, ...]:
        return tuple(
            item
            for item in self.message_records
            if item.user_id == user_id and item.conversation_id == conversation_id
        )[:limit]


def tenant_a_records() -> tuple[
    UserRecord,
    PromotionRecord,
    PayoutRecord,
    DocumentRecord,
    ConversationRecord,
    BusinessMessageRecord,
]:
    tenant = deterministic_business_seed().tenants[0]
    return (
        tenant.users[0],
        tenant.promotions[0],
        tenant.payouts[0],
        tenant.documents[0],
        tenant.conversations[0],
        tenant.messages[0],
    )


def run_context() -> RunContext:
    user, _, _, _, conversation, _ = tenant_a_records()
    return context().model_copy(
        update={
            "subject_id": user.user_id,
            "subject_revision": user.revision,
            "conversation_id": conversation.conversation_id,
            "conversation_revision": conversation.revision,
        }
    )


def reader(
    *,
    user: UserRecord | None = None,
    port: FakeBusinessReadPort | None = None,
    source: VersionedRef = TOOL,
) -> ScopedEvidenceReader:
    seed_user, promotion, payout, document, conversation, message = tenant_a_records()
    active_user = user or seed_user
    business_port = port or FakeBusinessReadPort(
        tenant_id=active_user.tenant_id,
        promotions=(promotion,),
        payouts=(payout,),
        documents=(document,),
        conversations=(conversation,),
        messages=(message,),
    )
    return ScopedEvidenceReader(
        FakeIdentityRepository(active_user),
        business_port,
        source_ref=source,
    )


class ScopedEvidenceReaderTests(unittest.TestCase):
    def test_user_profile_is_authoritative_revision_fenced_and_has_canonical_facts(
        self,
    ) -> None:
        outcome = reader().read_user(
            run_context(),
            intent_id=IntentId.BONUS_ELIGIBILITY,
            observed_at=NOW,
        )

        self.assertEqual(EvidenceReadStatus.COMPLETE, outcome.status)
        self.assertIsNone(outcome.code)
        self.assertEqual(1, len(outcome.items))
        item = outcome.items[0]
        self.assertEqual(EvidenceAuthority.AUTHORITATIVE, item.authority)
        self.assertEqual(EvidenceRevisionScope.SUBJECT, item.revision_scope)
        self.assertEqual("user-shared", item.resource_id)
        self.assertEqual(7, item.source_revision)
        self.assertEqual(NOW + timedelta(seconds=30), item.fresh_until)
        self.assertEqual(("PL",), evidence_fact_values(item, EvidenceFactName.ACCOUNT_COUNTRY))
        self.assertEqual(("vip",), evidence_fact_values(item, EvidenceFactName.ACCOUNT_ROLE))
        self.assertEqual((7,), evidence_fact_values(item, EvidenceFactName.ACCOUNT_REVISION))
        self.assertNotIn("shared@example.test", item.model_dump_json())
        assert_evidence_scope(run_context(), item, NOW)

    def test_promotions_require_exact_country_language_and_window(self) -> None:
        user, promotion, _, _, _, _ = tenant_a_records()
        port = FakeBusinessReadPort(tenant_id="tenant-a", promotions=(promotion,))
        evidence_reader = reader(user=user, port=port)

        accepted = evidence_reader.read_promotions(
            run_context(), language="pl", observed_at=NOW
        )
        rejected = evidence_reader.read_promotions(
            run_context(), language="de", observed_at=NOW
        )

        self.assertEqual(EvidenceReadStatus.COMPLETE, accepted.status)
        self.assertEqual(("welcome",), evidence_fact_values(
            accepted.items[0], EvidenceFactName.PROMOTION_ID
        ))
        self.assertEqual(("Promocja powitalna",), evidence_fact_values(
            accepted.items[0], EvidenceFactName.PROMOTION_NAME
        ))
        self.assertEqual(EvidenceRevisionScope.CATALOG, accepted.items[0].revision_scope)
        self.assertEqual(NOW + timedelta(minutes=5), accepted.items[0].fresh_until)
        self.assertEqual(EvidenceReadStatus.NO_DATA, rejected.status)
        self.assertEqual(EvidenceReadCode.NO_ELIGIBLE_PROMOTIONS, rejected.code)
        self.assertEqual((), rejected.items)
        self.assertEqual([("PL", "pl", 20), ("PL", "de", 20)], port.promotion_calls)

    def test_operator_shaped_language_fails_closed(self) -> None:
        with self.assertRaises(InvalidLookupKey):
            reader().read_promotions(
                run_context(),
                language={"$ne": "pl"},  # type: ignore[arg-type]
                observed_at=NOW,
            )

    def test_provider_cannot_exceed_a_reader_cardinality_ceiling(self) -> None:
        user, promotion, _, _, _, _ = tenant_a_records()

        class OverproducingPort(FakeBusinessReadPort):
            def eligible_promotions(
                self,
                *,
                country: str,
                language: str,
                observed_at: datetime,
                limit: int,
            ) -> tuple[PromotionRecord, ...]:
                return (promotion,) * (limit + 1)

        evidence_reader = reader(
            user=user,
            port=OverproducingPort(tenant_id="tenant-a"),
        )
        with self.assertRaises(RepositoryContractError):
            evidence_reader.read_promotions(
                run_context(), language="pl", observed_at=NOW
            )

    def test_latest_payout_exposes_only_normalized_category_and_allowlisted_reason(
        self,
    ) -> None:
        outcome = reader().read_latest_payout(run_context(), observed_at=NOW)
        item = outcome.items[0]
        serialized = item.model_dump_json()

        self.assertEqual(EvidenceReadStatus.COMPLETE, outcome.status)
        self.assertEqual(("cancelled",), evidence_fact_values(
            item, EvidenceFactName.PAYOUT_CATEGORY
        ))
        self.assertEqual(("payout.payment_method_unavailable",), evidence_fact_values(
            item, EvidenceFactName.PAYOUT_SAFE_REASON_CODE
        ))
        self.assertNotIn("payment_method_unavailable", serialized.replace(
            "payout.payment_method_unavailable", ""
        ))
        self.assertEqual(EvidenceRevisionScope.PAYOUT, item.revision_scope)
        self.assertEqual(NOW + timedelta(seconds=30), item.fresh_until)

    def test_unknown_payout_is_typed_and_does_not_disclose_provider_diagnostics(self) -> None:
        user, _, payout, _, _, _ = tenant_a_records()
        normalized = normalize_payout_status("provider-secret-state")
        unknown = PayoutRecord(
            tenant_id=payout.tenant_id,
            payout_id="payout-unknown",
            user_id=payout.user_id,
            amount_minor=payout.amount_minor,
            currency=payout.currency,
            raw_status=normalized.raw_status,
            normalized_category=normalized.normalized_category,
            safe_reason=normalized.safe_reason,
            revision=5,
            requested_at=payout.requested_at + timedelta(hours=1),
            updated_at=payout.updated_at + timedelta(hours=1),
        )
        port = FakeBusinessReadPort(tenant_id="tenant-a", payouts=(unknown,))

        outcome = reader(user=user, port=port).read_latest_payout(
            run_context(), observed_at=NOW
        )

        self.assertEqual(EvidenceReadStatus.UNKNOWN, outcome.status)
        self.assertEqual(EvidenceReadCode.PAYOUT_STATUS_UNKNOWN, outcome.code)
        self.assertEqual(("unknown",), evidence_fact_values(
            outcome.items[0], EvidenceFactName.PAYOUT_CATEGORY
        ))
        self.assertNotIn("provider-secret-state", outcome.model_dump_json())

    def test_document_results_are_stably_ordered_and_raw_reasons_never_escape(self) -> None:
        user, _, _, document, _, _ = tenant_a_records()
        unknown_status = normalize_document_status(
            "provider-secret-document-state",
            raw_reason="internal queue: fraud-score=99",
        )
        newer = DocumentRecord(
            tenant_id=document.tenant_id,
            document_id="document-newer",
            user_id=document.user_id,
            document_type="address",
            raw_status=unknown_status.raw_status,
            normalized_category=unknown_status.normalized_category,
            safe_reason=unknown_status.safe_reason,
            revision=3,
            submitted_at=document.submitted_at,
            updated_at=document.updated_at + timedelta(hours=1),
        )
        port = FakeBusinessReadPort(
            tenant_id="tenant-a",
            documents=(document, newer),
        )

        outcome = reader(user=user, port=port).read_document_statuses(
            run_context(), observed_at=NOW
        )

        self.assertEqual(EvidenceReadStatus.UNKNOWN, outcome.status)
        self.assertEqual(
            ("document-newer", "document-shared"),
            tuple(item.resource_id for item in outcome.items),
        )
        self.assertEqual(("unknown",), evidence_fact_values(
            outcome.items[0], EvidenceFactName.DOCUMENT_CATEGORY
        ))
        self.assertNotIn("provider-secret-document-state", outcome.model_dump_json())
        self.assertNotIn("fraud-score", outcome.model_dump_json())
        self.assertTrue(
            all(item.fresh_until == NOW + timedelta(seconds=60) for item in outcome.items)
        )

    def test_no_data_is_typed_without_fake_evidence(self) -> None:
        user, _, _, _, _, _ = tenant_a_records()
        empty = reader(user=user, port=FakeBusinessReadPort(tenant_id="tenant-a"))

        payout = empty.read_latest_payout(run_context(), observed_at=NOW)
        documents = empty.read_document_statuses(run_context(), observed_at=NOW)
        conversations = empty.read_recent_history(
            run_context(), intent_id=IntentId.PAYOUT_STATUS, observed_at=NOW
        )

        self.assertEqual(
            (
                (EvidenceReadStatus.NO_DATA, EvidenceReadCode.NO_PAYOUT, ()),
                (EvidenceReadStatus.NO_DATA, EvidenceReadCode.NO_DOCUMENTS, ()),
                (EvidenceReadStatus.NO_DATA, EvidenceReadCode.NO_CONVERSATIONS, ()),
            ),
            tuple((item.status, item.code, item.items) for item in (
                payout, documents, conversations
            )),
        )

    def test_history_is_bounded_ordered_and_marks_older_items_contextual(self) -> None:
        user, _, _, _, current, current_message = tenant_a_records()
        older = ConversationRecord(
            tenant_id="tenant-a",
            conversation_id="conversation-older",
            user_id=user.user_id,
            preferred_language="pl",
            revision=3,
            last_message_sequence=2,
            created_at=SEED_TIME - timedelta(days=2),
            updated_at=SEED_TIME - timedelta(days=1),
        )
        older_first = BusinessMessageRecord(
            tenant_id="tenant-a",
            message_id="older-1",
            conversation_id=older.conversation_id,
            user_id=user.user_id,
            sequence=1,
            direction=MessageDirection.INBOUND,
            text="Pierwsza wiadomość",
            language="pl",
            source_event_id="older-source-1",
            created_at=older.created_at,
        )
        older_second = BusinessMessageRecord(
            tenant_id="tenant-a",
            message_id="older-2",
            conversation_id=older.conversation_id,
            user_id=user.user_id,
            sequence=2,
            direction=MessageDirection.OUTBOUND,
            text="Druga wiadomość",
            language="pl",
            created_at=older.updated_at,
        )
        port = FakeBusinessReadPort(
            tenant_id="tenant-a",
            conversations=(older, current),
            messages=(older_second, current_message, older_first),
        )

        outcome = reader(user=user, port=port).read_recent_history(
            run_context(), intent_id=IntentId.PAYOUT_STATUS, observed_at=NOW
        )

        self.assertEqual(
            ("conversation-shared", "conversation-older"),
            tuple(item.resource_id for item in outcome.items),
        )
        current_item, older_item = outcome.items
        self.assertEqual("conversation.current_history", current_item.classification)
        self.assertEqual("conversation.contextual_history", older_item.classification)
        self.assertEqual((1, 2), evidence_fact_values(
            older_item, EvidenceFactName.MESSAGE_SEQUENCE
        ))
        self.assertEqual(("Pierwsza wiadomość", "Druga wiadomość"), evidence_fact_values(
            older_item, EvidenceFactName.MESSAGE_TEXT
        ))
        assert_evidence_scope(run_context(), current_item, NOW)
        with self.assertRaises(InvariantViolation):
            assert_evidence_scope(run_context(), older_item, NOW)

    def test_cross_tenant_context_and_records_fail_closed(self) -> None:
        with self.assertRaises(TenantScopeMismatch):
            reader().read_user(
                run_context().model_copy(update={"tenant_id": "tenant-b"}),
                intent_id=IntentId.BONUS_REQUEST,
                observed_at=NOW,
            )

        user, _, payout, _, _, _ = tenant_a_records()
        foreign = payout.model_copy(update={"tenant_id": "tenant-b"})
        port = FakeBusinessReadPort(tenant_id="tenant-a", payouts=(foreign,))
        with self.assertRaises(TenantScopeMismatch):
            reader(user=user, port=port).read_latest_payout(
                run_context(), observed_at=NOW
            )

    def test_unpinned_source_and_stale_subject_revision_fail_closed(self) -> None:
        with self.assertRaises(RepositoryContractError):
            reader(source=ref("tool", "other-reader")).read_user(
                run_context(),
                intent_id=IntentId.BONUS_REQUEST,
                observed_at=NOW,
            )

        with self.assertRaises(RepositoryContractError):
            reader().read_user(
                run_context().model_copy(update={"subject_revision": 6}),
                intent_id=IntentId.BONUS_REQUEST,
                observed_at=NOW,
            )


class FakeCollection:
    def __init__(self, documents: list[dict[str, object]]) -> None:
        self.documents = documents
        self.calls: list[tuple[dict[str, object], dict[str, object]]] = []

    def find(
        self,
        query: dict[str, object],
        **kwargs: object,
    ) -> list[dict[str, object]]:
        self.calls.append((query, kwargs))
        limit = kwargs.get("limit")
        if type(limit) is int:
            return self.documents[:limit]
        return list(self.documents)


class FakeDatabase:
    def __init__(self, values: Mapping[str, list[dict[str, object]]]) -> None:
        self.collections = {
            key: FakeCollection(documents) for key, documents in values.items()
        }

    def __getitem__(self, name: str) -> FakeCollection:
        return self.collections[name]


class MongoBusinessReadRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        _, promotion, payout, document, conversation, message = tenant_a_records()
        self.database = FakeDatabase(
            {
                "promotions": [business_document_payload(promotion)],
                "payouts": [business_document_payload(payout)],
                "document_statuses": [business_document_payload(document)],
                "conversations": [business_document_payload(conversation)],
                "messages": [business_document_payload(message)],
            }
        )
        self.repository = MongoBusinessReadRepository(
            self.database,
            tenant_id="tenant-a",
        )

    def test_queries_are_tenant_user_and_eligibility_scoped_with_bounded_sorts(self) -> None:
        promotions = self.repository.eligible_promotions(
            country="PL", language="pl", observed_at=NOW, limit=20
        )
        payout = self.repository.latest_payout(user_id="user-shared")
        documents = self.repository.document_statuses(user_id="user-shared", limit=20)
        conversations = self.repository.recent_conversations(
            user_id="user-shared", limit=5
        )
        messages = self.repository.messages(
            conversation_id="conversation-shared",
            user_id="user-shared",
            limit=10,
        )

        self.assertEqual(("welcome",), tuple(item.promotion_id for item in promotions))
        self.assertEqual("payout-shared", payout.payout_id if payout else None)
        self.assertEqual(("document-shared",), tuple(item.document_id for item in documents))
        self.assertEqual(
            ("conversation-shared",),
            tuple(item.conversation_id for item in conversations),
        )
        self.assertEqual((1,), tuple(item.sequence for item in messages))

        promotion_query, promotion_options = self.database["promotions"].calls[0]
        self.assertEqual("tenant-a", promotion_query["tenant_id"])
        self.assertEqual("PL", promotion_query["eligible_countries"])
        self.assertEqual("pl", promotion_query["presentations.language"])
        self.assertEqual(20, promotion_options["limit"])
        payout_query, payout_options = self.database["payouts"].calls[0]
        self.assertEqual(
            {"tenant_id": "tenant-a", "user_id": "user-shared"}, payout_query
        )
        self.assertEqual(
            [("requested_at", -1), ("payout_id", 1)], payout_options["sort"]
        )
        message_query, message_options = self.database["messages"].calls[0]
        self.assertEqual("tenant-a", message_query["tenant_id"])
        self.assertEqual("user-shared", message_query["user_id"])
        self.assertEqual("conversation-shared", message_query["conversation_id"])
        self.assertEqual(10, message_options["limit"])

    def test_operator_shaped_keys_and_excessive_limits_fail_before_query(self) -> None:
        with self.assertRaises(InvalidLookupKey):
            self.repository.latest_payout(
                user_id={"$ne": "user-shared"},  # type: ignore[arg-type]
            )
        with self.assertRaises(InvalidLookupKey):
            self.repository.document_statuses(user_id="user-shared", limit=21)
        with self.assertRaises(InvalidLookupKey):
            self.repository.eligible_promotions(
                country="pl", language="pl", observed_at=NOW, limit=20
            )
        self.assertEqual([], self.database["payouts"].calls)

    def test_corrupt_or_cross_tenant_documents_fail_closed(self) -> None:
        payout_document = self.database["payouts"].documents[0]
        payout_document["tenant_id"] = "tenant-b"
        with self.assertRaises(TenantScopeMismatch):
            self.repository.latest_payout(user_id="user-shared")

        payout_document["tenant_id"] = "tenant-a"
        payout_document["normalized_category"] = "provider-secret-state"
        with self.assertRaises(RepositoryContractError):
            self.repository.latest_payout(user_id="user-shared")


if __name__ == "__main__":
    unittest.main()
