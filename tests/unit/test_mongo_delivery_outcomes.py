from __future__ import annotations

import unittest
from datetime import timedelta
from unittest.mock import patch

from intent_platform.application.outbox import (
    OutboxCompletionProjectionError,
    OutboxEntryStatus,
)
from intent_platform.application.reply_delivery import (
    DELIVERY_DEADLINE_SECONDS,
    DeliveryProjectionNotReadyError,
)
from intent_platform.application.verified_reply_delivery import (
    prepare_verified_response_delivery,
)
from intent_platform.domain.base import ArtifactMeta, fingerprint_text
from intent_platform.domain.enums import (
    ActionName,
    IntentId,
    ReceiptStatus,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.storage.mongo_outbox import MongoActionOutboxRepository
from intent_platform.storage.mongo_runs import MongoSealedTurnRepository
from intent_platform.storage.outbox_codec import (
    outbox_document_payload,
    receipt_record_from_document,
)
from intent_platform.storage.outbox_models import ActionOutboxEntry, OutboxLeaseConflict
from intent_platform.storage.run_codec import run_document_payload, run_record_from_document
from intent_platform.storage.run_models import RunRecord

from tests.unit.test_mongo_ingress import _UNIQUE_KEYS, _FakeClient, _FakeDatabase
from tests.unit.test_mongo_runs import LEASE, NOW, _prepared_action, _seed
from tests.unit.test_verified_reply_delivery import (
    _context as _direct_context,
)
from tests.unit.test_verified_reply_delivery import (
    _outcome as _direct_outcome,
)
from tests.unit.test_verified_reply_delivery import (
    _verified_fence as _direct_verified_fence,
)

_UNIQUE_KEYS["runs"] = (
    ("tenant_id", "run_id"),
    ("tenant_id", "turn_id"),
)
_UNIQUE_KEYS["action_commands"] = (
    ("tenant_id", "command_id"),
    ("tenant_id", "idempotency_key"),
)
_UNIQUE_KEYS["execution_receipts"] = (
    ("tenant_id", "receipt_id"),
    ("tenant_id", "idempotency_key"),
)


def _receipt(
    command: ActionCommand,
    status: ReceiptStatus,
) -> ExecutionReceipt:
    binding = next(
        item
        for item in _prepared_action()[1].dependency_lock.action_bindings
        if item.binding_ref == command.action_binding_ref
    )
    completed = status == ReceiptStatus.COMPLETED
    subject_delta = int(completed and command.action == ActionName.REQUEST_BONUS)
    conversation_delta = int(
        completed and command.action in {ActionName.MARK_OPERATOR_REQUIRED, ActionName.STORE_REPLY}
    )
    receipt_id = "receipt-" + fingerprint_text("\x1f".join((command.command_id, status.value)))
    fence = command.revision_fence
    return ExecutionReceipt(
        meta=ArtifactMeta(
            artifact_id=receipt_id,
            tenant_id=command.meta.tenant_id,
            run_id=command.meta.run_id,
            created_at=NOW,
        ),
        receipt_id=receipt_id,
        command_ref=command.to_ref(),
        executor_ref=binding.executor_ref,
        action_binding_ref=binding.binding_ref,
        idempotency_key=command.idempotency_key,
        status=status,
        before_subject_revision=fence.expected_subject_revision,
        after_subject_revision=fence.expected_subject_revision + subject_delta,
        before_conversation_revision=fence.expected_conversation_revision,
        after_conversation_revision=(fence.expected_conversation_revision + conversation_delta),
        result_code=f"{command.action.value}_{status.value}",
        reconciliation_required=status == ReceiptStatus.AMBIGUOUS,
    )


def _launched() -> tuple[
    _FakeDatabase,
    _FakeClient,
    MongoSealedTurnRepository,
    MongoActionOutboxRepository,
    ActionCommand,
]:
    database = _FakeDatabase()
    client = _FakeClient(database)
    snapshot, context, fence, command, plan = _prepared_action()
    _seed(database, snapshot)
    database["turn_snapshots"].documents[0]["attempt_count"] = 0
    runs = MongoSealedTurnRepository(  # type: ignore[arg-type]
        database,
        client,
        tenant_id=context.tenant_id,
    )
    claimed = runs.claim_sealed_turn(
        worker_id="launch-worker",
        now=NOW,
        lease_until=NOW + LEASE,
    )
    assert claimed is not None
    runs.record_run(
        turn_id=context.turn_id,
        worker_id="launch-worker",
        context=context,
        fence=fence,
        reason_code="commit_fence_intact",
        command=command,
        reply_plan=plan,
        now=NOW,
    )
    outbox = MongoActionOutboxRepository(  # type: ignore[arg-type]
        database,
        client,
        tenant_id=context.tenant_id,
    )
    return database, client, runs, outbox, command


def _claim(
    repository: MongoActionOutboxRepository,
    *,
    worker_id: str,
) -> ActionCommand:
    entry = repository.claim_due_command(
        worker_id=worker_id,
        now=NOW,
        lease_until=NOW + LEASE,
    )
    assert entry is not None
    return entry.command


class MongoDeliveryOutcomeTests(unittest.TestCase):
    def test_completed_business_receipt_commits_terminal_parent_and_one_child(self) -> None:
        database, _, runs, outbox, source = _launched()
        self.assertEqual(source, _claim(outbox, worker_id="business-worker"))
        executing = runs.get_run(run_id=source.meta.run_id)
        assert executing is not None
        self.assertEqual(RunStatus.EXECUTING, executing.fence.status)

        source_receipt = _receipt(source, ReceiptStatus.COMPLETED)
        completed = outbox.complete_with_receipt(
            command_id=source.command_id,
            worker_id="business-worker",
            receipt=source_receipt,
            completed_at=NOW,
        )

        self.assertEqual(OutboxEntryStatus.COMPLETED, completed.status)
        parent = runs.get_run(run_id=source.meta.run_id)
        assert parent is not None
        self.assertEqual(RunStatus.COMPLETED, parent.fence.status)
        self.assertEqual(source_receipt, parent.receipt)
        self.assertEqual(2, len(database["runs"].documents))
        self.assertEqual(2, len(database["action_commands"].documents))
        child_document = next(
            item for item in database["runs"].documents if item["run_id"] != source.meta.run_id
        )
        child = runs.get_run(run_id=child_document["run_id"])
        assert child is not None and child.command is not None
        self.assertEqual(RunStatus.COMMAND_READY, child.fence.status)
        self.assertEqual(ActionName.STORE_REPLY, child.command.action)
        self.assertEqual(1, child.prepared_delivery.lineage.depth)  # type: ignore[union-attr]
        self.assertIsNone(child.receipt)

    def test_receipt_newer_than_completion_tick_sets_delivery_projection_clock(self) -> None:
        database, _, runs, outbox, source = _launched()
        self.assertEqual(source, _claim(outbox, worker_id="business-worker"))
        receipt_created_at = NOW + timedelta(microseconds=54_321)
        projection_at = NOW + timedelta(milliseconds=55)
        source_receipt = _receipt(source, ReceiptStatus.COMPLETED).model_copy(
            update={
                "meta": _receipt(source, ReceiptStatus.COMPLETED).meta.model_copy(
                    update={"created_at": receipt_created_at}
                )
            }
        )

        completed = outbox.complete_with_receipt(
            command_id=source.command_id,
            worker_id="business-worker",
            receipt=source_receipt,
            completed_at=NOW,
        )

        self.assertEqual(OutboxEntryStatus.COMPLETED, completed.status)
        self.assertEqual(receipt_created_at, completed.updated_at)
        parent = runs.get_run(run_id=source.meta.run_id)
        assert parent is not None
        self.assertEqual(RunStatus.COMPLETED, parent.fence.status)
        self.assertEqual(source_receipt, parent.receipt)
        child_document = next(
            item for item in database["runs"].documents if item["run_id"] != source.meta.run_id
        )
        child = runs.get_run(run_id=child_document["run_id"])
        assert child is not None and child.command is not None
        self.assertEqual(projection_at, child.created_at)
        self.assertEqual(projection_at, child.command.meta.created_at)
        self.assertEqual(
            projection_at + timedelta(seconds=DELIVERY_DEADLINE_SECONDS),
            child.command.deadline_at,
        )
        self.assertEqual(2, len(database["runs"].documents))
        self.assertEqual(2, len(database["action_commands"].documents))
        self.assertEqual(1, len(database["execution_receipts"].documents))

    def test_receipt_at_expired_lease_cannot_complete_from_a_stale_tick(self) -> None:
        database, _, _, outbox, source = _launched()
        lease_until = NOW + timedelta(milliseconds=50)
        claimed = outbox.claim_due_command(
            worker_id="business-worker",
            now=NOW,
            lease_until=lease_until,
        )
        assert claimed is not None
        self.assertEqual(source, claimed.command)
        source_receipt = _receipt(source, ReceiptStatus.COMPLETED).model_copy(
            update={
                "meta": _receipt(source, ReceiptStatus.COMPLETED).meta.model_copy(
                    update={"created_at": lease_until + timedelta(milliseconds=4)}
                )
            }
        )
        database["execution_receipts"]
        before = database.snapshot()

        with self.assertRaises(OutboxLeaseConflict):
            outbox.complete_with_receipt(
                command_id=source.command_id,
                worker_id="business-worker",
                receipt=source_receipt,
                completed_at=NOW,
            )

        self.assertEqual(before, database.snapshot())

    def test_recovered_business_receipt_gives_delivery_a_fresh_bounded_deadline(self) -> None:
        database, _, runs, outbox, source = _launched()
        self.assertEqual(source, _claim(outbox, worker_id="crashed-worker"))
        source_receipt = _receipt(source, ReceiptStatus.COMPLETED)
        recovered_at = NOW + LEASE + timedelta(seconds=1)

        reclaimed = outbox.claim_due_command(
            worker_id="recovery-worker",
            now=recovered_at,
            lease_until=recovered_at + LEASE,
        )
        assert reclaimed is not None
        self.assertEqual(source, reclaimed.command)
        outbox.complete_with_receipt(
            command_id=source.command_id,
            worker_id="recovery-worker",
            receipt=source_receipt,
            completed_at=recovered_at,
        )

        delivery = outbox.claim_due_command(
            worker_id="delivery-worker",
            now=recovered_at,
            lease_until=recovered_at + LEASE,
        )
        assert delivery is not None
        self.assertEqual(ActionName.STORE_REPLY, delivery.command.action)
        self.assertEqual(
            recovered_at + timedelta(seconds=DELIVERY_DEADLINE_SECONDS),
            delivery.command.deadline_at,
        )
        child = runs.get_run(run_id=delivery.command.meta.run_id)
        assert child is not None
        self.assertEqual(delivery.command.deadline_at, child.context.deadline_at)
        self.assertEqual(recovered_at, child.created_at)
        self.assertEqual(recovered_at, delivery.created_at)
        self.assertEqual(recovered_at, delivery.available_at)
        child_document = next(
            item for item in database["runs"].documents if item["run_id"] == delivery.run_id
        )
        self.assertEqual(recovered_at, child_document["created_at"])

    def test_rejected_delivery_projection_rolls_back_and_surfaces_retry_signal(self) -> None:
        database, _, runs, outbox, source = _launched()
        _claim(outbox, worker_id="business-worker")
        database["execution_receipts"]
        before = database.snapshot()

        with (
            patch(
                "intent_platform.storage.mongo_outbox.prepare_receipt_backed_delivery",
                side_effect=DeliveryProjectionNotReadyError(
                    "injected recoverable projection clock rejection"
                ),
            ),
            self.assertRaises(OutboxCompletionProjectionError),
        ):
            outbox.complete_with_receipt(
                command_id=source.command_id,
                worker_id="business-worker",
                receipt=_receipt(source, ReceiptStatus.COMPLETED),
                completed_at=NOW,
            )

        self.assertEqual(before, database.snapshot())
        parent = runs.get_run(run_id=source.meta.run_id)
        assert parent is not None
        self.assertEqual(RunStatus.EXECUTING, parent.fence.status)
        self.assertIsNone(parent.receipt)

    def test_unexpected_delivery_invariant_error_is_not_mapped_to_retry(self) -> None:
        database, _, runs, outbox, source = _launched()
        _claim(outbox, worker_id="business-worker")
        database["execution_receipts"]
        before = database.snapshot()

        with (
            patch(
                "intent_platform.storage.mongo_outbox.prepare_receipt_backed_delivery",
                side_effect=ValueError("injected irreparable invariant failure"),
            ),
            self.assertRaisesRegex(ValueError, "irreparable invariant failure"),
        ):
            outbox.complete_with_receipt(
                command_id=source.command_id,
                worker_id="business-worker",
                receipt=_receipt(source, ReceiptStatus.COMPLETED),
                completed_at=NOW,
            )

        self.assertEqual(before, database.snapshot())
        parent = runs.get_run(run_id=source.meta.run_id)
        assert parent is not None
        self.assertEqual(RunStatus.EXECUTING, parent.fence.status)
        self.assertIsNone(parent.receipt)

    def test_store_reply_receipt_completes_child_without_a_grandchild(self) -> None:
        database, _, runs, outbox, source = _launched()
        _claim(outbox, worker_id="business-worker")
        outbox.complete_with_receipt(
            command_id=source.command_id,
            worker_id="business-worker",
            receipt=_receipt(source, ReceiptStatus.COMPLETED),
            completed_at=NOW,
        )
        child_command = _claim(outbox, worker_id="delivery-worker")
        self.assertEqual(ActionName.STORE_REPLY, child_command.action)

        outbox.complete_with_receipt(
            command_id=child_command.command_id,
            worker_id="delivery-worker",
            receipt=_receipt(child_command, ReceiptStatus.COMPLETED),
            completed_at=NOW,
        )

        child = runs.get_run(run_id=child_command.meta.run_id)
        assert child is not None
        self.assertEqual(RunStatus.COMPLETED, child.fence.status)
        self.assertEqual(2, len(database["runs"].documents))
        self.assertEqual(2, len(database["action_commands"].documents))
        self.assertEqual(2, len(database["execution_receipts"].documents))

    def test_direct_safe_clarification_completes_once_with_its_exact_receipt(self) -> None:
        database = _FakeDatabase()
        client = _FakeClient(database)
        context = _direct_context()
        verification, response = _direct_outcome(
            IntentId.UNKNOWN,
            text="This source wording must be replaced.",
            reason="intent.unknown",
            decision=VerificationDecision.NEEDS_CLARIFICATION,
        )
        prepared = prepare_verified_response_delivery(
            context,
            _direct_verified_fence(),
            verification,
            response,
            response.meta.created_at + timedelta(seconds=1),
        )
        assert prepared is not None
        record = RunRecord(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id,
            context=context,
            fence=prepared.fence,
            reason_code="clarification_required",
            command=prepared.command,
            reply_plan=prepared.reply_plan,
            verified_delivery=prepared,
            created_at=prepared.command.meta.created_at,
        )
        database["conversations"].documents.append(
            {
                "tenant_id": context.tenant_id,
                "conversation_id": context.conversation_id,
                "user_id": context.subject_id,
                "preferred_language": "ru",
                "revision": context.conversation_revision,
                "last_message_sequence": context.conversation_revision,
                "delivery_proof_epoch": 0,
                "requires_operator": False,
                "created_at": context.deadline_at - timedelta(minutes=1),
                "updated_at": context.deadline_at - timedelta(seconds=1),
            }
        )
        database["runs"].documents.append(run_document_payload(record))
        database["action_commands"].documents.append(
            outbox_document_payload(
                ActionOutboxEntry(
                    tenant_id=context.tenant_id,
                    run_id=context.run_id,
                    command_id=prepared.command.command_id,
                    idempotency_key=prepared.command.idempotency_key,
                    command=prepared.command,
                    available_at=prepared.command.meta.created_at,
                    created_at=prepared.command.meta.created_at,
                    updated_at=prepared.command.meta.created_at,
                )
            )
        )
        outbox = MongoActionOutboxRepository(  # type: ignore[arg-type]
            database,
            client,
            tenant_id=context.tenant_id,
        )
        claimed = outbox.claim_due_command(
            worker_id="direct-delivery-worker",
            now=prepared.command.meta.created_at,
            lease_until=prepared.command.deadline_at,
        )
        assert claimed is not None
        self.assertEqual(prepared.command, claimed.command)
        binding = next(
            item
            for item in context.dependency_lock.action_bindings
            if item.binding_ref == prepared.command.action_binding_ref
        )
        receipt = ExecutionReceipt(
            meta=ArtifactMeta(
                artifact_id="receipt-direct-clarification",
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                created_at=prepared.command.meta.created_at + timedelta(seconds=1),
            ),
            receipt_id="receipt-direct-clarification",
            command_ref=prepared.command.to_ref(),
            executor_ref=binding.executor_ref,
            action_binding_ref=binding.binding_ref,
            idempotency_key=prepared.command.idempotency_key,
            status=ReceiptStatus.COMPLETED,
            before_subject_revision=(
                prepared.command.revision_fence.expected_subject_revision
            ),
            after_subject_revision=(
                prepared.command.revision_fence.expected_subject_revision
            ),
            before_conversation_revision=(
                prepared.command.revision_fence.expected_conversation_revision
            ),
            after_conversation_revision=(
                prepared.command.revision_fence.expected_conversation_revision + 1
            ),
            result_code="store_reply_completed",
            reconciliation_required=False,
        )

        completed = outbox.complete_with_receipt(
            command_id=prepared.command.command_id,
            worker_id="direct-delivery-worker",
            receipt=receipt,
            completed_at=receipt.meta.created_at,
        )

        self.assertEqual(OutboxEntryStatus.COMPLETED, completed.status)
        self.assertEqual(1, len(database["runs"].documents))
        self.assertEqual(1, len(database["action_commands"].documents))
        self.assertEqual(1, len(database["execution_receipts"].documents))
        stored = run_record_from_document(database["runs"].documents[0])
        self.assertEqual(RunStatus.COMPLETED, stored.fence.status)
        self.assertEqual(receipt, stored.receipt)
        stored_receipt = receipt_record_from_document(
            database["execution_receipts"].documents[0]
        )
        self.assertEqual(receipt, stored_receipt.receipt)
        self.assertIsNone(
            outbox.claim_due_command(
                worker_id="another-worker",
                now=receipt.meta.created_at,
                lease_until=receipt.meta.created_at + LEASE,
            )
        )

    def test_noncompleted_business_receipts_never_create_delivery(self) -> None:
        expected = {
            ReceiptStatus.FAILED: RunStatus.FAILED,
            ReceiptStatus.REJECTED_STALE: RunStatus.FAILED,
            ReceiptStatus.CANCELLED: RunStatus.CANCELLED,
            ReceiptStatus.AMBIGUOUS: RunStatus.RECONCILING,
        }
        for receipt_status, run_status in expected.items():
            with self.subTest(receipt_status=receipt_status):
                database, _, runs, outbox, source = _launched()
                _claim(outbox, worker_id="business-worker")
                receipt = _receipt(source, receipt_status)

                outbox.complete_with_receipt(
                    command_id=source.command_id,
                    worker_id="business-worker",
                    receipt=receipt,
                    completed_at=NOW,
                )

                parent = runs.get_run(run_id=source.meta.run_id)
                assert parent is not None
                self.assertEqual(run_status, parent.fence.status)
                self.assertEqual(receipt, parent.receipt)
                self.assertEqual(1, len(database["runs"].documents))
                self.assertEqual(1, len(database["action_commands"].documents))

    def test_child_insert_failure_rolls_back_receipt_run_and_queue_updates(self) -> None:
        database, _, runs, outbox, source = _launched()
        _claim(outbox, worker_id="business-worker")
        database["execution_receipts"]
        before = database.snapshot()
        database["runs"].fail_insert = True

        with self.assertRaises(RuntimeError):
            outbox.complete_with_receipt(
                command_id=source.command_id,
                worker_id="business-worker",
                receipt=_receipt(source, ReceiptStatus.COMPLETED),
                completed_at=NOW,
            )

        self.assertEqual(before, database.snapshot())
        parent = runs.get_run(run_id=source.meta.run_id)
        assert parent is not None
        self.assertEqual(RunStatus.EXECUTING, parent.fence.status)
        self.assertIsNone(parent.receipt)

    def test_dead_letter_commits_the_run_and_queue_terminally_together(self) -> None:
        _, _, runs, outbox, source = _launched()
        _claim(outbox, worker_id="business-worker")

        dead = outbox.dead_letter(
            command_id=source.command_id,
            worker_id="business-worker",
            now=NOW,
            reason_code="executor_rejected_command",
        )

        run = runs.get_run(run_id=source.meta.run_id)
        assert run is not None
        self.assertEqual(OutboxEntryStatus.DEAD_LETTER, dead.status)
        self.assertEqual(RunStatus.DEAD_LETTERED, run.fence.status)
        self.assertIsNone(run.receipt)


if __name__ == "__main__":
    unittest.main()
