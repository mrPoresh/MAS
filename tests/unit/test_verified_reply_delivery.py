from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from bson import BSON
from bson.codec_options import CodecOptions
from intent_platform.application.default_action_policies import default_action_dependency_lock
from intent_platform.application.verified_reply_delivery import (
    PreparedVerifiedResponseDelivery,
    prepare_verified_response_delivery,
)
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import (
    ArtifactMeta,
    VersionedRef,
    fingerprint_artifact_refs,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import IntentVerification, VerificationResult
from intent_platform.domain.enums import ActionName, IntentId, RunStatus, VerificationDecision
from intent_platform.domain.read_outcomes import (
    CombinedReadOnlyResponse,
    ResponseIntentPart,
)
from intent_platform.storage.run_codec import (
    ceil_to_bson_millisecond,
    run_document_payload,
    run_record_from_document,
)
from intent_platform.storage.run_models import RunRecord
from pydantic import ValidationError

NOW = datetime(2026, 8, 25, 10, 0, tzinfo=UTC)
LOCK = default_action_dependency_lock()
VERIFIER = VersionedRef(
    kind="verifier",
    definition_id="verified-reply-test",
    version="1.0.0",
    fingerprint=fingerprint_text("verified-reply-test:v1"),
)
POLICY = VersionedRef(
    kind="policy",
    definition_id="verified-reply-test",
    version="1.0.0",
    fingerprint=fingerprint_text("verified-reply-policy:v1"),
)


def _meta(artifact_id: str, *, created_at: datetime = NOW) -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id="tenant-a",
        run_id="run-1",
        created_at=created_at,
    )


def _context() -> RunContext:
    return RunContext(
        tenant_id="tenant-a",
        subject_id="user-1",
        conversation_id="conversation-1",
        turn_id="turn-1",
        turn_fingerprint=fingerprint_text("turn-1"),
        run_id="run-1",
        conversation_revision=3,
        subject_revision=7,
        scenario_ref=LOCK.scenario,
        dependency_lock=LOCK,
        deadline_at=NOW + timedelta(seconds=30),
    )


def _verified_fence() -> ActiveRunFence:
    return ActiveRunFence(
        tenant_id="tenant-a",
        conversation_id="conversation-1",
        turn_id="turn-1",
        run_id="run-1",
        run_revision=4,
        conversation_revision=3,
        turn_high_watermark=3,
        status=RunStatus.VERIFIED,
    )


def _outcome(
    intent: IntentId,
    *,
    text: str,
    reason: str,
    decision: VerificationDecision = VerificationDecision.APPROVED,
    language: str = "en",
) -> tuple[VerificationResult, CombinedReadOnlyResponse]:
    intent_result = IntentVerification(
        meta=_meta("intent-verification-1"),
        intent_id=intent,
        decision=decision,
        reason_codes=(reason,),
    )
    verification = VerificationResult(
        meta=_meta("verification-1"),
        verifier_ref=VERIFIER,
        policy_refs=(POLICY,),
        intent_results=(intent_result,),
        aggregate_decision=decision,
        evidence_bundle_fingerprint=fingerprint_artifact_refs(()),
    )
    part = ResponseIntentPart(
        meta=_meta("response-part-1"),
        intent_id=intent,
        decision=decision,
        reason_codes=(reason,),
        text=text,
    )
    response = CombinedReadOnlyResponse(
        meta=_meta("response-1"),
        verification_ref=verification.to_ref(),
        language=language,
        intent_parts=(part,),
        aggregate_decision=decision,
        partial=decision
        in {
            VerificationDecision.NEEDS_CONTEXT,
            VerificationDecision.NEEDS_CLARIFICATION,
            VerificationDecision.REJECTED,
        },
        clarification_required=decision == VerificationDecision.NEEDS_CLARIFICATION,
        handoff_required=(
            intent in {IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR}
            and decision == VerificationDecision.APPROVED
        )
        or decision == VerificationDecision.HANDOFF,
        text=text,
    )
    return verification, response


class VerifiedReplyDeliveryTests(unittest.TestCase):
    def test_greeting_prepares_one_direct_store_reply_with_exact_authority_chain(self) -> None:
        verification, response = _outcome(
            IntentId.GREETING,
            text="Hello. What would you like to know?",
            reason="greeting.acknowledged",
        )

        prepared = prepare_verified_response_delivery(
            _context(),
            _verified_fence(),
            verification,
            response,
            NOW + timedelta(seconds=1),
        )

        assert prepared is not None
        self.assertEqual("verified_response", prepared.delivery_origin)
        self.assertEqual(ActionName.STORE_REPLY, prepared.command.action)
        self.assertEqual(response.text, prepared.reply_plan.text)
        self.assertEqual(prepared.proposal.to_ref(), prepared.authorization.proposal_ref)
        self.assertEqual(prepared.authorization.to_ref(), prepared.command.authorization_ref)
        self.assertEqual(prepared.command.command_id, prepared.commit.command_id)
        self.assertEqual(RunStatus.COMMAND_READY, prepared.fence.status)
        self.assertEqual(1, len(prepared.commands))

    def test_command_deadline_is_capped_by_the_authorization_ttl(self) -> None:
        verification, response = _outcome(
            IntentId.GREETING,
            text="Hello.",
            reason="greeting.acknowledged",
        )
        context = _context().model_copy(
            update={"deadline_at": NOW + timedelta(minutes=5)}
        )

        prepared = prepare_verified_response_delivery(
            context,
            _verified_fence(),
            verification,
            response,
            NOW + timedelta(seconds=1),
        )

        assert prepared is not None
        self.assertEqual(NOW + timedelta(seconds=61), prepared.command.deadline_at)
        self.assertEqual(
            prepared.authorization.valid_until,
            prepared.command.deadline_at,
        )

    def test_action_owned_pre_action_text_is_replaced_with_explicit_no_effect_text(self) -> None:
        verification, response = _outcome(
            IntentId.BONUS_REQUEST,
            text="Your loyalty bonus request has been accepted for processing.",
            reason="bonus.eligible_request_not_submitted",
        )

        prepared = prepare_verified_response_delivery(
            _context(),
            _verified_fence(),
            verification,
            response,
            NOW + timedelta(seconds=1),
        )

        assert prepared is not None
        self.assertNotIn("accepted", prepared.reply_plan.text)
        self.assertIn("no request has been recorded yet", prepared.reply_plan.text)
        self.assertEqual(prepared.reply_plan.text, prepared.command.arguments.text)

    def test_bonus_request_status_is_delivered_as_read_only_information(self) -> None:
        verification, response = _outcome(
            IntentId.BONUS_REQUEST_STATUS,
            text="Your previous loyalty bonus request is already being reviewed.",
            reason="bonus.request_in_review",
        )

        prepared = prepare_verified_response_delivery(
            _context(),
            _verified_fence(),
            verification,
            response,
            NOW + timedelta(seconds=1),
        )

        assert prepared is not None
        self.assertEqual(ActionName.STORE_REPLY, prepared.command.action)
        self.assertEqual(response.text, prepared.reply_plan.text)

    def test_operator_information_never_claims_that_routing_happened(self) -> None:
        verification, response = _outcome(
            IntentId.HUMAN_OPERATOR,
            text="Your request has been routed to an operator.",
            reason="operator.requested",
        )

        prepared = prepare_verified_response_delivery(
            _context(),
            _verified_fence(),
            verification,
            response,
            NOW + timedelta(seconds=1),
        )

        assert prepared is not None
        self.assertIn("has not been routed yet", prepared.reply_plan.text)

    def test_unknown_clarification_uses_a_deterministic_safe_reply(self) -> None:
        verification, response = _outcome(
            IntentId.UNKNOWN,
            text="Untrusted wording that must not become the outbound reply.",
            reason="intent.unknown",
            decision=VerificationDecision.NEEDS_CLARIFICATION,
        )

        prepared = prepare_verified_response_delivery(
            _context(),
            _verified_fence(),
            verification,
            response,
            NOW + timedelta(seconds=1),
        )

        assert prepared is not None
        self.assertEqual(
            "Please clarify what you need help with.",
            prepared.reply_plan.text,
        )
        self.assertNotIn("Untrusted", prepared.command.arguments.text)
        self.assertEqual(
            ("verified_safe_clarification",),
            prepared.authorization.reason_codes,
        )

    def test_handoff_unknown_and_unpinned_store_reply_fail_closed(self) -> None:
        handoff_verification, handoff_response = _outcome(
            IntentId.UNKNOWN,
            text="An operator has been assigned.",
            reason="intent.unknown",
            decision=VerificationDecision.HANDOFF,
        )
        self.assertIsNone(
            prepare_verified_response_delivery(
                _context(),
                _verified_fence(),
                handoff_verification,
                handoff_response,
                NOW + timedelta(seconds=1),
            )
        )

        greeting_verification, greeting_response = _outcome(
            IntentId.GREETING,
            text="Hello.",
            reason="greeting.acknowledged",
        )
        context = _context().model_copy(
            update={
                "dependency_lock": LOCK.model_copy(
                    update={
                        "actions": tuple(
                            item for item in LOCK.actions if item.definition_id != "store-reply"
                        )
                    }
                )
            }
        )
        self.assertIsNone(
            prepare_verified_response_delivery(
                context,
                _verified_fence(),
                greeting_verification,
                greeting_response,
                NOW + timedelta(seconds=1),
            )
        )

    def test_bundle_rejects_tampered_final_text(self) -> None:
        verification, response = _outcome(
            IntentId.GREETING,
            text="Hello.",
            reason="greeting.acknowledged",
        )
        prepared = prepare_verified_response_delivery(
            _context(),
            _verified_fence(),
            verification,
            response,
            NOW + timedelta(seconds=1),
        )
        assert prepared is not None
        tampered_plan = prepared.reply_plan.model_copy(
            update={"text": "The bonus was granted."}
        )

        with self.assertRaises(ValidationError):
            PreparedVerifiedResponseDelivery.model_validate(
                prepared.model_dump(mode="python") | {"reply_plan": tampered_plan}
            )

    def test_run_storage_round_trip_preserves_the_discriminated_direct_bundle(self) -> None:
        verification, response = _outcome(
            IntentId.GREETING,
            text="Hello.",
            reason="greeting.acknowledged",
        )
        prepared = prepare_verified_response_delivery(
            _context(),
            _verified_fence(),
            verification,
            response,
            NOW + timedelta(seconds=1),
        )
        assert prepared is not None
        record = RunRecord(
            tenant_id=prepared.context.tenant_id,
            run_id=prepared.context.run_id,
            conversation_id=prepared.context.conversation_id,
            turn_id=prepared.context.turn_id,
            context=prepared.context,
            fence=prepared.fence,
            reason_code="read_only_run_completed",
            command=prepared.command,
            reply_plan=prepared.reply_plan,
            verified_delivery=prepared,
            created_at=NOW + timedelta(seconds=1),
        )

        restored = run_record_from_document(run_document_payload(record))

        self.assertEqual(record, restored)
        assert restored.verified_delivery is not None
        self.assertEqual("verified_response", restored.verified_delivery.delivery_origin)

    def test_live_shaped_microsecond_clock_round_trips_through_real_bson(self) -> None:
        verification, response = _outcome(
            IntentId.GREETING,
            text="Hello.",
            reason="greeting.acknowledged",
        )
        context = _context().model_copy(
            update={
                "deadline_at": ceil_to_bson_millisecond(
                    NOW + timedelta(seconds=30, microseconds=317_648)
                )
            }
        )
        prepared_at = ceil_to_bson_millisecond(
            NOW + timedelta(seconds=1, microseconds=249_109)
        )
        prepared = prepare_verified_response_delivery(
            context,
            _verified_fence(),
            verification,
            response,
            prepared_at,
        )
        assert prepared is not None
        record = _direct_run_record(prepared, created_at=prepared_at)

        stored = BSON.encode(run_document_payload(record)).decode(
            codec_options=CodecOptions(tz_aware=True)
        )
        restored = run_record_from_document(stored)

        self.assertEqual(record, restored)
        self.assertEqual(0, restored.context.deadline_at.microsecond % 1_000)
        assert restored.command is not None
        self.assertEqual(0, restored.command.meta.created_at.microsecond % 1_000)

    def test_legacy_bson_truncation_is_repaired_only_from_exact_json_provenance(self) -> None:
        record = _legacy_microsecond_run_record()
        stored = _legacy_bson_document(record)

        restored = run_record_from_document(stored)

        assert record.verified_delivery is not None
        self.assertEqual(record.verified_delivery.context, restored.context)
        self.assertEqual(record.verified_delivery.command, restored.command)
        self.assertEqual(record.verified_delivery.reply_plan, restored.reply_plan)
        self.assertEqual(
            record.verified_delivery.commit,
            restored.fence.action_commit,
        )
        with self.assertRaisesRegex(TypeError, "millisecond precision"):
            run_document_payload(restored)

    def test_legacy_repair_rejects_same_millisecond_non_bson_outer_value(self) -> None:
        record = _legacy_microsecond_run_record()
        stored = _legacy_bson_document(record)
        command = stored["command"]
        assert isinstance(command, dict)
        meta = command["meta"]
        assert isinstance(meta, dict)
        nested = record.verified_delivery
        assert nested is not None
        meta["created_at"] = nested.command.meta.created_at.replace(microsecond=249_456)

        with self.assertRaises(ValidationError):
            run_record_from_document(stored)


def _direct_run_record(
    prepared: PreparedVerifiedResponseDelivery,
    *,
    created_at: datetime,
) -> RunRecord:
    return RunRecord(
        tenant_id=prepared.context.tenant_id,
        run_id=prepared.context.run_id,
        conversation_id=prepared.context.conversation_id,
        turn_id=prepared.context.turn_id,
        context=prepared.context,
        fence=prepared.fence,
        reason_code="read_only_run_completed",
        command=prepared.command,
        reply_plan=prepared.reply_plan,
        verified_delivery=prepared,
        created_at=created_at,
    )


def _legacy_microsecond_run_record() -> RunRecord:
    verification, response = _outcome(
        IntentId.GREETING,
        text="Hello.",
        reason="greeting.acknowledged",
    )
    context = _context().model_copy(
        update={"deadline_at": NOW + timedelta(seconds=30, microseconds=317_648)}
    )
    prepared_at = NOW + timedelta(seconds=1, microseconds=249_109)
    prepared = prepare_verified_response_delivery(
        context,
        _verified_fence(),
        verification,
        response,
        prepared_at,
    )
    assert prepared is not None
    return _direct_run_record(prepared, created_at=prepared_at)


def _legacy_bson_document(record: RunRecord) -> dict[str, object]:
    """Encode the exact mixed representation written before the clock fence."""

    values = record.model_dump(mode="python")
    assert record.verified_delivery is not None
    values["verified_delivery"] = record.verified_delivery.model_dump_json()
    return BSON.encode(values).decode(codec_options=CodecOptions(tz_aware=True))


if __name__ == "__main__":
    unittest.main()
