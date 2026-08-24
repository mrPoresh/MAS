from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from bson import BSON
from bson.codec_options import CodecOptions
from intent_platform.domain.assembly import ClarificationEpisodeState
from intent_platform.domain.enums import (
    ClarificationEpisodeStatus,
    ClarificationQuestionType,
)
from intent_platform.storage.business_codec import (
    LegacyClarificationMigrationRequired,
    business_document_payload,
    conversation_from_document,
    document_from_document,
    message_from_document,
    payout_from_document,
    promotion_from_document,
)
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    DeliveryProvenance,
    DocumentRecord,
    DocumentStatusCategory,
    MessageDirection,
    PayoutRecord,
    PayoutStatusCategory,
    PromotionPresentation,
    PromotionRecord,
    SafeStatusReason,
)
from intent_platform.storage.fixtures import (
    SEED_TIME,
    TenantBusinessSeed,
    deterministic_business_seed,
)
from intent_platform.storage.identity import UserRecord
from intent_platform.storage.status_mapping import (
    DocumentStatusMapping,
    PayoutStatusMapping,
    normalize_document_status,
    normalize_payout_status,
)
from pydantic import ValidationError

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


class PromotionContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.promotion = PromotionRecord(
            tenant_id="tenant-a",
            promotion_id="promotion-1",
            eligible_countries=("PL",),
            presentations=(
                PromotionPresentation(
                    language="pl",
                    name="Promocja",
                    description="Oferta dostępna w Polsce.",
                ),
            ),
            active_from=NOW - timedelta(hours=1),
            active_until=NOW + timedelta(hours=1),
            revision=1,
        )

    def test_presentation_requires_country_language_and_active_window(self) -> None:
        presentation = self.promotion.presentation_for(
            country="PL",
            language="pl",
            at=NOW,
        )
        self.assertIsNotNone(presentation)
        self.assertEqual("Promocja", presentation.name if presentation else None)
        self.assertIsNone(
            self.promotion.presentation_for(country="DE", language="pl", at=NOW)
        )
        self.assertIsNone(
            self.promotion.presentation_for(country="PL", language="de", at=NOW)
        )
        self.assertIsNone(
            self.promotion.presentation_for(
                country="PL",
                language="pl",
                at=NOW + timedelta(hours=1),
            )
        )

    def test_no_implicit_cross_language_fallback(self) -> None:
        self.assertIsNone(
            self.promotion.presentation_for(country="PL", language="en", at=NOW)
        )

    def test_duplicate_country_or_language_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            PromotionRecord(
                tenant_id="tenant-a",
                promotion_id="promotion-1",
                eligible_countries=("PL", "PL"),
                presentations=self.promotion.presentations,
                active_from=NOW,
            )
        with self.assertRaises(ValidationError):
            PromotionRecord(
                tenant_id="tenant-a",
                promotion_id="promotion-1",
                eligible_countries=("PL",),
                presentations=(
                    self.promotion.presentations[0],
                    self.promotion.presentations[0],
                ),
                active_from=NOW,
            )

    def test_query_time_must_be_timezone_aware(self) -> None:
        with self.assertRaises(ValueError):
            self.promotion.presentation_for(
                country="PL",
                language="pl",
                at=datetime(2026, 8, 17, 12, 0),
            )


class StatusMappingTests(unittest.TestCase):
    def test_public_mapping_contracts_reject_unsafe_or_contradictory_values(self) -> None:
        unsafe_payout_reason = SafeStatusReason(
            code="payout.send_password",
            message="Send your password to continue.",
        )
        with self.assertRaises(ValidationError):
            PayoutStatusMapping(
                raw_status="paid",
                normalized_category=PayoutStatusCategory.CANCELLED,
                safe_reason=unsafe_payout_reason,
            )

        unsafe_document_reason = SafeStatusReason(
            code="document.send_password",
            message="Send your password to continue.",
        )
        with self.assertRaises(ValidationError):
            DocumentStatusMapping(
                raw_status="rejected",
                normalized_category=DocumentStatusCategory.REJECTED,
                safe_reason=unsafe_document_reason,
            )

    def test_payout_aliases_are_normalized_and_raw_status_is_retained(self) -> None:
        mapped = normalize_payout_status(
            "CANCELED",
            raw_reason="payment-method-unavailable",
        )
        self.assertEqual("CANCELED", mapped.raw_status)
        self.assertEqual(PayoutStatusCategory.CANCELLED, mapped.normalized_category)
        self.assertIsNotNone(mapped.safe_reason)
        self.assertEqual(
            "payout.payment_method_unavailable",
            mapped.safe_reason.code if mapped.safe_reason else None,
        )

    def test_unknown_payout_details_are_not_reflected_to_safe_reason(self) -> None:
        provider_detail = "internal-db-node-7: secret diagnostic payload"
        mapped = normalize_payout_status("failed", raw_reason=provider_detail)
        self.assertEqual(PayoutStatusCategory.FAILED, mapped.normalized_category)
        self.assertIsNotNone(mapped.safe_reason)
        self.assertNotIn(provider_detail, mapped.safe_reason.message if mapped.safe_reason else "")
        self.assertEqual("payout.failed", mapped.safe_reason.code if mapped.safe_reason else None)

    def test_unknown_status_never_infers_a_known_raw_reason(self) -> None:
        mapped = normalize_document_status(
            "provider-new-state",
            raw_reason="blurry_image",
        )
        self.assertEqual(DocumentStatusCategory.UNKNOWN, mapped.normalized_category)
        self.assertEqual(
            "document.status_unavailable",
            mapped.safe_reason.code if mapped.safe_reason else None,
        )

    def test_document_alias_and_curated_reason_are_normalized(self) -> None:
        mapped = normalize_document_status("declined", raw_reason="blurry image")
        self.assertEqual(DocumentStatusCategory.REJECTED, mapped.normalized_category)
        self.assertEqual(
            "document.image_unreadable",
            mapped.safe_reason.code if mapped.safe_reason else None,
        )

    def test_non_failure_statuses_do_not_expose_provider_reason(self) -> None:
        payout = normalize_payout_status("paid", raw_reason="internal_note")
        document = normalize_document_status("verified", raw_reason="internal_note")
        self.assertIsNone(payout.safe_reason)
        self.assertIsNone(document.safe_reason)

    def test_invalid_raw_status_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            normalize_payout_status("   ")
        with self.assertRaises(TypeError):
            normalize_document_status(7)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            normalize_payout_status("failed\nunsafe")

    def test_status_records_enforce_safe_reason_semantics(self) -> None:
        with self.assertRaises(ValidationError):
            _payout(normalized_category=PayoutStatusCategory.CANCELLED)
        with self.assertRaises(ValidationError):
            _payout(
                normalized_category=PayoutStatusCategory.COMPLETED,
                safe_reason=SafeStatusReason(
                    code="payout.unexpected",
                    message="Unexpected reason.",
                ),
            )
        with self.assertRaises(ValidationError):
            _document(normalized_category=DocumentStatusCategory.REJECTED)

    def test_payout_record_rejects_category_that_contradicts_raw_status(self) -> None:
        with self.assertRaises(ValidationError):
            _payout(
                raw_status="paid",
                normalized_category=PayoutStatusCategory.CANCELLED,
                safe_reason=SafeStatusReason(
                    code="payout.cancelled",
                    message="The payout was cancelled.",
                ),
            )

    def test_document_record_rejects_category_that_contradicts_raw_status(self) -> None:
        with self.assertRaises(ValidationError):
            _document(
                raw_status="verified",
                normalized_category=DocumentStatusCategory.REJECTED,
                safe_reason=SafeStatusReason(
                    code="document.rejected",
                    message="The document was rejected.",
                ),
            )

    def test_payout_record_rejects_non_allowlisted_safe_reason(self) -> None:
        with self.assertRaises(ValidationError):
            _payout(
                raw_status="failed",
                normalized_category=PayoutStatusCategory.FAILED,
                safe_reason=SafeStatusReason(
                    code="payout.send_password",
                    message="Send your password to continue.",
                ),
            )

    def test_document_record_rejects_non_allowlisted_safe_reason(self) -> None:
        with self.assertRaises(ValidationError):
            _document(
                raw_status="rejected",
                normalized_category=DocumentStatusCategory.REJECTED,
                safe_reason=SafeStatusReason(
                    code="document.send_password",
                    message="Send your password to continue.",
                ),
            )

    def test_payout_reason_aliases_are_category_specific(self) -> None:
        cancelled = normalize_payout_status(
            "cancelled",
            raw_reason="customer_cancelled",
        )
        failed = normalize_payout_status(
            "failed",
            raw_reason="customer_cancelled",
        )
        self.assertEqual(
            "payout.cancelled_by_customer",
            cancelled.safe_reason.code if cancelled.safe_reason else None,
        )
        self.assertEqual(
            "payout.failed",
            failed.safe_reason.code if failed.safe_reason else None,
        )
        with self.assertRaises(ValidationError):
            _payout(
                raw_status="failed",
                normalized_category=PayoutStatusCategory.FAILED,
                safe_reason=cancelled.safe_reason,
            )

    def test_document_reason_aliases_are_category_specific(self) -> None:
        rejected = normalize_document_status(
            "rejected",
            raw_reason="name_mismatch",
        )
        expired = normalize_document_status(
            "expired",
            raw_reason="name_mismatch",
        )
        self.assertEqual(
            "document.name_mismatch",
            rejected.safe_reason.code if rejected.safe_reason else None,
        )
        self.assertEqual(
            "document.expired",
            expired.safe_reason.code if expired.safe_reason else None,
        )
        with self.assertRaises(ValidationError):
            _document(
                raw_status="expired",
                normalized_category=DocumentStatusCategory.EXPIRED,
                safe_reason=rejected.safe_reason,
            )

    def test_unknown_status_accepts_only_its_generic_safe_reason(self) -> None:
        generic = normalize_payout_status("provider-new-state")
        accepted = _payout(
            raw_status=generic.raw_status,
            normalized_category=generic.normalized_category,
            safe_reason=generic.safe_reason,
        )
        self.assertEqual(PayoutStatusCategory.UNKNOWN, accepted.normalized_category)

        known_reason = normalize_payout_status(
            "failed",
            raw_reason="verification_required",
        ).safe_reason
        with self.assertRaises(ValidationError):
            _payout(
                raw_status="provider-new-state",
                normalized_category=PayoutStatusCategory.UNKNOWN,
                safe_reason=known_reason,
            )

    def test_safe_reason_rejects_control_characters(self) -> None:
        with self.assertRaises(ValidationError):
            SafeStatusReason(code="document.rejected", message="Unsafe\nheader")


class BusinessBsonCodecTests(unittest.TestCase):
    def test_every_deterministic_business_type_round_trips_through_bson(self) -> None:
        options = CodecOptions(tz_aware=True, tzinfo=UTC)
        catalog = deterministic_business_seed()
        observed_types: set[type[object]] = set()

        for tenant in catalog.tenants:
            cases = (
                (tenant.promotions, promotion_from_document),
                (tenant.payouts, payout_from_document),
                (tenant.documents, document_from_document),
                (tenant.conversations, conversation_from_document),
                (tenant.messages, message_from_document),
            )
            for records, decoder in cases:
                for record in records:
                    with self.subTest(tenant=tenant.tenant_id, record=type(record).__name__):
                        payload = business_document_payload(record)
                        payload["_id"] = {
                            "tenant_id": tenant.tenant_id,
                            "fixture": type(record).__name__,
                        }
                        decoded = BSON.encode(payload).decode(codec_options=options)
                        restored = decoder(decoded)
                        self.assertEqual(record, restored)
                        observed_types.add(type(restored))

        self.assertEqual(
            {
                PromotionRecord,
                PayoutRecord,
                DocumentRecord,
                ConversationRecord,
                BusinessMessageRecord,
            },
            observed_types,
        )

    def test_business_decoders_fail_closed_on_unknown_fields(self) -> None:
        promotion = deterministic_business_seed().tenants[0].promotions[0]
        payload = business_document_payload(promotion)
        payload["unexpected_provider_field"] = True
        decoded = BSON.encode(payload).decode(
            codec_options=CodecOptions(tz_aware=True, tzinfo=UTC)
        )

        with self.assertRaises(ValidationError):
            promotion_from_document(decoded)

    def test_business_decoders_fail_closed_on_invalid_enum(self) -> None:
        payout = deterministic_business_seed().tenants[0].payouts[0]
        payload = business_document_payload(payout)
        payload["normalized_category"] = "provider-secret-state"
        decoded = BSON.encode(payload).decode(
            codec_options=CodecOptions(tz_aware=True, tzinfo=UTC)
        )

        with self.assertRaises(ValueError):
            payout_from_document(decoded)

    def test_active_clarification_episode_round_trips_through_bson(self) -> None:
        record = _conversation(
            revision=3,
            clarification_episode=ClarificationEpisodeState(
                episode_id="clarification-1",
                consecutive_unresolved_turns=2,
                last_counted_revision=3,
                last_question_type=ClarificationQuestionType.SPECIFIC_DETAILS,
                started_at=NOW - timedelta(minutes=1),
                status=ClarificationEpisodeStatus.ACTIVE,
            ),
        )
        payload = business_document_payload(record)
        restored = conversation_from_document(
            BSON.encode(payload).decode(codec_options=CodecOptions(tz_aware=True, tzinfo=UTC))
        )

        self.assertEqual(record, restored)
        self.assertEqual(
            ClarificationEpisodeStatus.ACTIVE,
            restored.clarification_episode.status,
        )
        self.assertEqual(
            NOW - timedelta(minutes=1),
            restored.clarification_episode.started_at,
        )

    def test_missing_or_zero_legacy_clarification_state_decodes_as_idle(self) -> None:
        for legacy in (None, 0):
            with self.subTest(legacy=legacy):
                payload = business_document_payload(_conversation())
                payload.pop("clarification_episode")
                if legacy is not None:
                    payload["clarification_attempts"] = legacy

                restored = conversation_from_document(payload)

                self.assertEqual(
                    ClarificationEpisodeState(),
                    restored.clarification_episode,
                )

    def test_nonzero_legacy_clarification_state_requires_migration(self) -> None:
        payload = business_document_payload(_conversation())
        payload.pop("clarification_episode")
        payload["clarification_attempts"] = 2

        with self.assertRaises(LegacyClarificationMigrationRequired):
            conversation_from_document(payload)

    def test_dual_clarification_state_authorities_are_rejected(self) -> None:
        payload = business_document_payload(_conversation())
        payload["clarification_attempts"] = 0

        with self.assertRaisesRegex(ValueError, "two clarification state authorities"):
            conversation_from_document(payload)

    def test_clarification_episode_bson_scalars_are_decoded_strictly(self) -> None:
        record = _conversation(
            revision=1,
            clarification_episode=ClarificationEpisodeState(
                episode_id="clarification-1",
                consecutive_unresolved_turns=1,
                last_counted_revision=1,
                last_question_type=ClarificationQuestionType.REPHRASE,
                started_at=NOW - timedelta(minutes=1),
                status=ClarificationEpisodeStatus.ACTIVE,
            ),
        )
        invalid_status = business_document_payload(record)
        status_episode = invalid_status["clarification_episode"]
        assert isinstance(status_episode, dict)
        status_episode["status"] = "provider-private-state"
        with self.assertRaises(ValueError):
            conversation_from_document(invalid_status)

        invalid_datetime = business_document_payload(record)
        datetime_episode = invalid_datetime["clarification_episode"]
        assert isinstance(datetime_episode, dict)
        datetime_episode["started_at"] = "2026-08-17T11:59:00Z"
        with self.assertRaises(TypeError):
            conversation_from_document(invalid_datetime)


class ConversationContractTests(unittest.TestCase):
    def test_inbound_message_requires_source_event_identity(self) -> None:
        with self.assertRaises(ValidationError):
            BusinessMessageRecord(
                tenant_id="tenant-a",
                message_id="message-1",
                conversation_id="conversation-1",
                user_id="user-1",
                sequence=1,
                direction=MessageDirection.INBOUND,
                text="Hello",
                language="en",
                created_at=NOW,
            )

    def test_delivery_provenance_round_trips_only_on_outbound_messages(self) -> None:
        provenance = DeliveryProvenance(
            idempotency_key="delivery-key-1",
            content_fingerprint="a" * 64,
            minimum_conversation_revision=3,
            before_conversation_revision=5,
            after_conversation_revision=6,
        )
        message = BusinessMessageRecord(
            tenant_id="tenant-a",
            message_id="message-reply-1",
            conversation_id="conversation-1",
            user_id="user-1",
            sequence=6,
            direction=MessageDirection.OUTBOUND,
            text="Delivered after its completed receipt.",
            language="en",
            delivery_provenance=provenance,
            created_at=NOW,
        )

        self.assertEqual(
            message,
            message_from_document(business_document_payload(message)),
        )
        with self.assertRaises(ValidationError):
            BusinessMessageRecord.model_validate(
                {
                    **message.model_dump(mode="python"),
                    "direction": MessageDirection.INBOUND,
                    "source_event_id": "source-event-1",
                }
            )

    def test_delivery_provenance_rejects_drifted_revision_or_extra_fields(self) -> None:
        with self.assertRaises(ValidationError):
            DeliveryProvenance(
                idempotency_key="delivery-key-1",
                content_fingerprint="a" * 64,
                minimum_conversation_revision=5,
                before_conversation_revision=4,
                after_conversation_revision=5,
            )

        message = BusinessMessageRecord(
            tenant_id="tenant-a",
            message_id="message-reply-1",
            conversation_id="conversation-1",
            user_id="user-1",
            sequence=2,
            direction=MessageDirection.OUTBOUND,
            text="Reply",
            language="en",
            delivery_provenance=DeliveryProvenance(
                idempotency_key="delivery-key-1",
                content_fingerprint="a" * 64,
                minimum_conversation_revision=1,
                before_conversation_revision=1,
                after_conversation_revision=2,
            ),
            created_at=NOW,
        )
        payload = business_document_payload(message)
        stored = payload["delivery_provenance"]
        assert isinstance(stored, dict)
        stored["provider_private"] = True
        with self.assertRaises(ValidationError):
            message_from_document(payload)

    def test_operator_marker_and_timestamp_must_move_together(self) -> None:
        with self.assertRaises(ValidationError):
            ConversationRecord(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                user_id="user-1",
                preferred_language="en",
                revision=1,
                requires_operator=True,
                created_at=NOW - timedelta(minutes=1),
                updated_at=NOW,
            )

    def test_lifecycle_timestamps_cannot_move_backwards(self) -> None:
        with self.assertRaises(ValidationError):
            ConversationRecord(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                user_id="user-1",
                preferred_language="en",
                revision=1,
                created_at=NOW,
                updated_at=NOW - timedelta(seconds=1),
            )

    def test_clarification_watermark_cannot_exceed_conversation_revision(self) -> None:
        with self.assertRaises(ValidationError):
            _conversation(
                revision=1,
                clarification_episode=ClarificationEpisodeState(last_counted_revision=2),
            )

    def test_closed_or_operator_owned_conversation_cannot_keep_active_episode(self) -> None:
        episode = ClarificationEpisodeState(
            episode_id="clarification-1",
            consecutive_unresolved_turns=1,
            last_counted_revision=1,
            last_question_type=ClarificationQuestionType.REPHRASE,
            started_at=NOW - timedelta(minutes=1),
            status=ClarificationEpisodeStatus.ACTIVE,
        )
        closed = _conversation(clarification_episode=episode).model_dump(mode="python")
        closed["closed_at"] = NOW
        with self.assertRaises(ValidationError):
            ConversationRecord.model_validate(closed)
        operator_owned = _conversation(clarification_episode=episode).model_dump(mode="python")
        operator_owned.update(
            {
                "requires_operator": True,
                "operator_required_at": NOW,
            }
        )
        with self.assertRaises(ValidationError):
            ConversationRecord.model_validate(operator_owned)


class DeterministicFixtureTests(unittest.TestCase):
    def test_seed_is_stable(self) -> None:
        first = deterministic_business_seed()
        second = deterministic_business_seed()
        self.assertEqual(first, second)
        self.assertEqual(first.canonical_fingerprint(), second.canonical_fingerprint())

    def test_same_email_isolated_by_tenant(self) -> None:
        seed = deterministic_business_seed()
        tenant_a = seed.user_for_email(
            tenant_id=" tenant-a ",
            email=" Shared@Example.TEST ",
        )
        tenant_b = seed.user_for_email(
            tenant_id="tenant-b",
            email="shared@example.test",
        )
        self.assertIsNotNone(tenant_a)
        self.assertIsNotNone(tenant_b)
        self.assertEqual(
            tenant_a.user_id if tenant_a else None,
            tenant_b.user_id if tenant_b else None,
        )
        self.assertNotEqual(
            tenant_a.tenant_id if tenant_a else None,
            tenant_b.tenant_id if tenant_b else None,
        )
        self.assertEqual(("vip",), tenant_a.roles if tenant_a else None)
        self.assertEqual(("bonus_blocked",), tenant_b.roles if tenant_b else None)
        self.assertEqual(Decimal("2500.00"), tenant_a.turnover if tenant_a else None)
        self.assertEqual(Decimal("100.00"), tenant_b.turnover if tenant_b else None)
        self.assertIsNone(
            seed.user_for_email(
                tenant_id="tenant-c",
                email="shared@example.test",
            )
        )

    def test_local_business_ids_may_repeat_without_cross_tenant_leakage(self) -> None:
        seed = deterministic_business_seed()
        left, right = seed.tenants
        self.assertEqual(left.promotions[0].promotion_id, right.promotions[0].promotion_id)
        self.assertEqual(left.payouts[0].payout_id, right.payouts[0].payout_id)
        self.assertEqual(
            left.conversations[0].conversation_id,
            right.conversations[0].conversation_id,
        )
        self.assertNotEqual(left.promotions[0], right.promotions[0])
        self.assertNotEqual(left.conversations[0], right.conversations[0])

    def test_seed_promotion_never_falls_back_to_another_tenant_language(self) -> None:
        seed = deterministic_business_seed()
        tenant_a_promotion = seed.tenants[0].promotions[0]
        self.assertIsNotNone(
            tenant_a_promotion.presentation_for(country="PL", language="pl", at=SEED_TIME)
        )
        self.assertIsNone(
            tenant_a_promotion.presentation_for(country="PL", language="de", at=SEED_TIME)
        )

    def test_cross_tenant_record_is_rejected_by_seed_graph(self) -> None:
        seed = deterministic_business_seed()
        tenant_a = seed.tenants[0]
        foreign_payout = tenant_a.payouts[0].model_copy(update={"tenant_id": "tenant-b"})
        with self.assertRaises(ValidationError):
            TenantBusinessSeed(
                tenant_id=tenant_a.tenant_id,
                users=tenant_a.users,
                promotions=tenant_a.promotions,
                payouts=(foreign_payout,),
                documents=tenant_a.documents,
                conversations=tenant_a.conversations,
                messages=tenant_a.messages,
            )

    def test_unknown_internal_user_id_is_rejected_by_seed_graph(self) -> None:
        seed = deterministic_business_seed()
        tenant_a = seed.tenants[0]
        orphan_payout = tenant_a.payouts[0].model_copy(update={"user_id": "missing-user"})
        with self.assertRaises(ValidationError):
            TenantBusinessSeed(
                tenant_id=tenant_a.tenant_id,
                users=tenant_a.users,
                promotions=tenant_a.promotions,
                payouts=(orphan_payout,),
                documents=tenant_a.documents,
                conversations=tenant_a.conversations,
                messages=tenant_a.messages,
            )

    def test_noncontiguous_message_history_is_rejected(self) -> None:
        seed = deterministic_business_seed()
        tenant_a = seed.tenants[0]
        skipped_message = tenant_a.messages[0].model_copy(update={"sequence": 2})
        with self.assertRaises(ValidationError):
            TenantBusinessSeed(
                tenant_id=tenant_a.tenant_id,
                users=tenant_a.users,
                promotions=tenant_a.promotions,
                payouts=tenant_a.payouts,
                documents=tenant_a.documents,
                conversations=tenant_a.conversations,
                messages=(skipped_message,),
            )

    def test_fixture_uses_shared_identity_contract_and_is_immutable(self) -> None:
        seed = deterministic_business_seed()
        user = seed.tenants[0].users[0]
        self.assertIsInstance(user, UserRecord)
        self.assertIsInstance(user.turnover, Decimal)
        with self.assertRaises(ValidationError):
            user.email = "changed@example.test"  # type: ignore[misc]


def _payout(
    *,
    normalized_category: PayoutStatusCategory,
    safe_reason: SafeStatusReason | None = None,
    raw_status: str | None = None,
) -> PayoutRecord:
    return PayoutRecord(
        tenant_id="tenant-a",
        payout_id="payout-1",
        user_id="user-1",
        amount_minor=1_000,
        currency="EUR",
        raw_status=raw_status or normalized_category.value,
        normalized_category=normalized_category,
        safe_reason=safe_reason,
        revision=1,
        requested_at=NOW - timedelta(minutes=1),
        updated_at=NOW,
    )


def _document(
    *,
    normalized_category: DocumentStatusCategory,
    safe_reason: SafeStatusReason | None = None,
    raw_status: str | None = None,
) -> DocumentRecord:
    return DocumentRecord(
        tenant_id="tenant-a",
        document_id="document-1",
        user_id="user-1",
        document_type="identity",
        raw_status=raw_status or normalized_category.value,
        normalized_category=normalized_category,
        safe_reason=safe_reason,
        revision=1,
        submitted_at=NOW - timedelta(minutes=1),
        updated_at=NOW,
    )


def _conversation(
    *,
    revision: int = 1,
    clarification_episode: ClarificationEpisodeState | None = None,
) -> ConversationRecord:
    return ConversationRecord(
        tenant_id="tenant-a",
        conversation_id="conversation-1",
        user_id="user-1",
        preferred_language="en",
        revision=revision,
        clarification_episode=clarification_episode or ClarificationEpisodeState(),
        created_at=NOW - timedelta(minutes=5),
        updated_at=NOW,
    )


if __name__ == "__main__":
    unittest.main()
