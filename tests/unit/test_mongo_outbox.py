from __future__ import annotations

import unittest
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import Self

from bson import BSON
from bson.codec_options import CodecOptions
from intent_platform.application.action_executors import (
    StoreReplyExecutor,
    reply_content_fingerprint,
)
from intent_platform.application.outbox import (
    ActionOutboxWorker,
    OutboxEntryStatus,
    OutboxRetryableError,
    OutboxTickDisposition,
)
from intent_platform.domain.base import ArtifactMeta
from intent_platform.domain.decisions import StoreReplyArgs
from intent_platform.domain.enums import ReceiptStatus, RunStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.storage.business_codec import message_from_document
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.mongo_mutations import MongoReplyStore
from intent_platform.storage.mongo_outbox import MongoActionOutboxRepository
from intent_platform.storage.outbox_codec import (
    outbox_document_payload,
    outbox_entry_from_document,
    receipt_document_payload,
    receipt_record_from_document,
)
from intent_platform.storage.outbox_models import (
    ActionOutboxEntry,
    ExecutionReceiptRecord,
    OutboxLeaseConflict,
    OutboxReceiptConflict,
)
from intent_platform.storage.run_codec import (
    ceil_to_bson_millisecond,
    run_document_payload,
    run_record_from_document,
)
from intent_platform.storage.run_models import RunRecord

from tests.unit.factories import NOW
from tests.unit.test_mongo_ingress import _UNIQUE_KEYS, _FakeClient, _FakeDatabase
from tests.unit.test_mongo_runs import _prepared_action
from tests.unit.test_verified_reply_delivery import (
    _legacy_bson_document,
    _legacy_microsecond_run_record,
)

# The durable outbox reuses the shared fake Mongo harness; these are the unique
# indexes the real deployment declares in infra/mongo/index-manifest.json.
_UNIQUE_KEYS["action_commands"] = (
    ("tenant_id", "command_id"),
    ("tenant_id", "idempotency_key"),
)
_UNIQUE_KEYS["execution_receipts"] = (
    ("tenant_id", "receipt_id"),
    ("tenant_id", "idempotency_key"),
)
_UNIQUE_KEYS["runs"] = (
    ("tenant_id", "run_id"),
    ("tenant_id", "turn_id"),
)

_, CONTEXT, FENCE, COMMAND, REPLY_PLAN = _prepared_action()
LEASE = timedelta(seconds=30)


def _repository(
    database: _FakeDatabase | None = None,
    *,
    tenant_id: str = "tenant-a",
) -> MongoActionOutboxRepository:
    selected = database if database is not None else _FakeDatabase()
    return MongoActionOutboxRepository(
        selected,  # type: ignore[arg-type]
        _FakeClient(selected),  # type: ignore[arg-type]
        tenant_id=tenant_id,
    )


def _enqueued(
    database: _FakeDatabase,
    *,
    command: ActionCommand = COMMAND,
    available_at: datetime = NOW,
) -> MongoActionOutboxRepository:
    repository = MongoActionOutboxRepository(  # type: ignore[arg-type]
        database,
        _FakeClient(database),
        tenant_id="tenant-a",
    )
    run = RunRecord(
        tenant_id=CONTEXT.tenant_id,
        run_id=CONTEXT.run_id,
        conversation_id=CONTEXT.conversation_id,
        turn_id=CONTEXT.turn_id,
        context=CONTEXT,
        fence=FENCE,
        reason_code="commit_fence_intact",
        command=command,
        reply_plan=REPLY_PLAN,
        created_at=NOW,
    )
    run_document = run_document_payload(run)
    run_document["_id"] = {"tenant_id": run.tenant_id, "run_id": run.run_id}
    database["runs"].insert_one(run_document)
    command_document = outbox_document_payload(
        ActionOutboxEntry(
            tenant_id="tenant-a",
            run_id="run-1",
            command_id=command.command_id,
            idempotency_key=command.idempotency_key,
            command=command,
            available_at=available_at,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    command_document["_id"] = "command-row-1"
    database["action_commands"].insert_one(command_document)
    return repository


def _receipt(status: ReceiptStatus = ReceiptStatus.COMPLETED) -> ExecutionReceipt:
    binding = next(
        item
        for item in CONTEXT.dependency_lock.action_bindings
        if item.binding_ref == COMMAND.action_binding_ref
    )
    completed = status == ReceiptStatus.COMPLETED
    return ExecutionReceipt(
        meta=ArtifactMeta(
            artifact_id="receipt-1",
            tenant_id=COMMAND.meta.tenant_id,
            run_id=COMMAND.meta.run_id,
            created_at=NOW,
        ),
        receipt_id="receipt-1",
        command_ref=COMMAND.to_ref(),
        executor_ref=binding.executor_ref,
        action_binding_ref=COMMAND.action_binding_ref,
        idempotency_key=COMMAND.idempotency_key,
        status=status,
        before_subject_revision=COMMAND.revision_fence.expected_subject_revision,
        after_subject_revision=COMMAND.revision_fence.expected_subject_revision,
        before_conversation_revision=(COMMAND.revision_fence.expected_conversation_revision),
        after_conversation_revision=(
            COMMAND.revision_fence.expected_conversation_revision + int(completed)
        ),
        result_code="result",
        reconciliation_required=status == ReceiptStatus.AMBIGUOUS,
    )


def _legacy_direct_enqueued(
    database: _FakeDatabase,
) -> tuple[MongoActionOutboxRepository, RunRecord]:
    record = _legacy_microsecond_run_record()
    run_document = _legacy_bson_document(record)
    run_document["_id"] = {"tenant_id": record.tenant_id, "run_id": record.run_id}
    database["runs"].insert_one(run_document)
    assert record.command is not None
    command_document = outbox_document_payload(
        ActionOutboxEntry(
            tenant_id=record.tenant_id,
            run_id=record.run_id,
            command_id=record.command.command_id,
            idempotency_key=record.command.idempotency_key,
            command=record.command,
            available_at=record.created_at,
            created_at=record.created_at,
            updated_at=record.created_at,
        )
    )
    stored_command = BSON.encode(command_document).decode(
        codec_options=CodecOptions(tz_aware=True)
    )
    stored_command["_id"] = "legacy-direct-command-row"
    database["action_commands"].insert_one(stored_command)
    return _repository(database), record


class _Executor:
    def __init__(self, receipt: ExecutionReceipt) -> None:
        self._receipt = receipt
        self.calls = 0

    def execute(self, command: ActionCommand, *, now: object) -> ExecutionReceipt:
        self.calls += 1
        return self._receipt


class _LabelledMongoError(RuntimeError):
    def __init__(self, *, label: str | None = None, code: int | None = None) -> None:
        self._label = label
        self.code = code
        super().__init__(label or f"mongo error {code}")

    def has_error_label(self, label: str) -> bool:
        return label == self._label


class _FailingTransaction(AbstractContextManager[object]):
    def __init__(self, error: Exception) -> None:
        self._error = error

    def __enter__(self) -> object:
        raise self._error

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        del exc_type, exc_value, traceback


class _FailingSession(AbstractContextManager["_FailingSession"]):
    def __init__(self, error: Exception) -> None:
        self._error = error

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        del exc_type, exc_value, traceback

    def start_transaction(self) -> _FailingTransaction:
        return _FailingTransaction(self._error)


class _FailingClient:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def start_session(self) -> _FailingSession:
        return _FailingSession(self._error)


class MongoOutboxTransactionBoundaryTests(unittest.TestCase):
    def test_transaction_capable_client_is_mandatory(self) -> None:
        with self.assertRaises(TypeError):
            MongoActionOutboxRepository(  # type: ignore[arg-type]
                _FakeDatabase(),
                None,
                tenant_id="tenant-a",
            )

    def test_driver_transaction_labels_and_write_conflict_are_retryable(self) -> None:
        failures = (
            _LabelledMongoError(label="TransientTransactionError"),
            _LabelledMongoError(label="UnknownTransactionCommitResult"),
            _LabelledMongoError(code=112),
            _LabelledMongoError(code=251),
        )
        for failure in failures:
            with self.subTest(failure=str(failure)):
                repository = MongoActionOutboxRepository(  # type: ignore[arg-type]
                    _FakeDatabase(),
                    _FailingClient(failure),
                    tenant_id="tenant-a",
                )
                with self.assertRaises(OutboxRetryableError):
                    repository.claim_due_command(
                        worker_id="worker-1",
                        now=NOW,
                        lease_until=NOW + LEASE,
                    )

    def test_retryable_receipt_lookup_error_does_not_escape_raw(self) -> None:
        database = _FakeDatabase()
        repository = _repository(database)

        def fail_lookup(*args: object, **kwargs: object) -> object:
            del args, kwargs
            raise _LabelledMongoError(label="TransientTransactionError")

        database["execution_receipts"].find_one = fail_lookup  # type: ignore[method-assign]

        with self.assertRaises(OutboxRetryableError):
            repository.find_receipt(idempotency_key="receipt-key")

    def test_retryable_release_error_does_not_escape_raw(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        def fail_release(*args: object, **kwargs: object) -> object:
            del args, kwargs
            raise _LabelledMongoError(code=112)

        database["action_commands"].find_one_and_update = fail_release  # type: ignore[method-assign]

        with self.assertRaises(OutboxRetryableError):
            repository.release_for_retry(
                command_id=COMMAND.command_id,
                worker_id="worker-1",
                now=NOW,
                available_at=NOW + timedelta(seconds=1),
                reason_code="executor_failed",
            )


class MongoOutboxLegacyQuarantineTests(unittest.TestCase):
    def test_v2_command_ready_run_can_advance_to_executing(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        database["runs"].documents[0]["schema_version"] = "2.0"

        claimed = repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        self.assertIsNotNone(claimed)
        persisted = run_record_from_document(database["runs"].documents[0])
        self.assertEqual("2.0", persisted.schema_version)
        self.assertEqual(RunStatus.EXECUTING, persisted.fence.status)

    def test_v2_executing_run_can_be_dead_lettered(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        database["runs"].documents[0]["schema_version"] = "2.0"
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        dead = repository.dead_letter(
            command_id=COMMAND.command_id,
            worker_id="worker-1",
            now=NOW,
            reason_code="retry_budget_exhausted",
        )

        self.assertEqual(OutboxEntryStatus.DEAD_LETTER, dead.status)
        persisted = run_record_from_document(database["runs"].documents[0])
        self.assertEqual("2.0", persisted.schema_version)
        self.assertEqual(RunStatus.DEAD_LETTERED, persisted.fence.status)

    def test_exact_legacy_bson_command_uses_the_strict_run_command(self) -> None:
        database = _FakeDatabase()
        repository, record = _legacy_direct_enqueued(database)

        claimed = repository.claim_due_command(
            worker_id="worker-1",
            now=record.created_at + timedelta(seconds=1),
            lease_until=record.created_at + timedelta(seconds=1) + LEASE,
        )

        assert claimed is not None and record.command is not None
        self.assertEqual(record.command, claimed.command)
        self.assertEqual(
            OutboxEntryStatus.LEASED.value,
            database["action_commands"].documents[0]["status"],
        )
        persisted = run_record_from_document(database["runs"].documents[0])
        self.assertEqual(record.command, persisted.command)

    def test_legacy_direct_delivery_completes_with_exact_reply_provenance(self) -> None:
        database = _FakeDatabase()
        repository, record = _legacy_direct_enqueued(database)
        database["runs"].documents[0]["schema_version"] = "2.0"
        record = record.model_copy(update={"schema_version": "2.0"})
        assert record.command is not None
        arguments = record.command.arguments
        assert isinstance(arguments, StoreReplyArgs)
        execution_at = ceil_to_bson_millisecond(
            record.created_at + timedelta(seconds=1)
        )
        database["conversations"].insert_one(
            {
                "tenant_id": record.tenant_id,
                "conversation_id": record.conversation_id,
                "user_id": record.context.subject_id,
                "preferred_language": arguments.language,
                "revision": record.command.revision_fence.expected_conversation_revision,
                "last_message_sequence": 1,
                "delivery_proof_epoch": 0,
                "requires_operator": False,
                "created_at": record.created_at - timedelta(minutes=1),
                "updated_at": record.created_at,
            }
        )

        claimed = repository.claim_due_command(
            worker_id="worker-1",
            now=execution_at,
            lease_until=execution_at + LEASE,
        )

        assert claimed is not None
        self.assertEqual(record.command, claimed.command)
        binding = next(
            item
            for item in record.context.dependency_lock.action_bindings
            if item.binding_ref == claimed.command.action_binding_ref
        )
        receipt = StoreReplyExecutor(
            replies=MongoReplyStore(
                _FakeClient(database),  # type: ignore[arg-type]
                database,  # type: ignore[arg-type]
                tenant_id=record.tenant_id,
                clock=lambda: execution_at,
            ),
            binding=binding,
        ).execute(claimed.command, now=execution_at)
        completed = repository.complete_with_receipt(
            command_id=claimed.command_id,
            worker_id="worker-1",
            receipt=receipt,
            completed_at=receipt.meta.created_at,
        )

        self.assertEqual(OutboxEntryStatus.COMPLETED, completed.status)
        persisted_run = run_record_from_document(database["runs"].documents[0])
        self.assertEqual("3.0", persisted_run.schema_version)
        self.assertEqual(RunStatus.COMPLETED, persisted_run.fence.status)
        self.assertEqual(record.command, persisted_run.command)
        self.assertEqual(receipt, persisted_run.receipt)
        self.assertEqual(3, persisted_run.receipt_visible_from_sequence)
        self.assertEqual(
            1,
            database["conversations"].documents[0]["delivery_proof_epoch"],
        )
        persisted_receipt = receipt_record_from_document(
            database["execution_receipts"].documents[0]
        )
        self.assertEqual(receipt, persisted_receipt.receipt)

        message = message_from_document(database["messages"].documents[0])
        self.assertEqual(arguments.text, message.text)
        self.assertEqual(arguments.language, message.language)
        assert message.delivery_provenance is not None
        self.assertEqual(
            claimed.command.idempotency_key,
            message.delivery_provenance.idempotency_key,
        )
        self.assertEqual(
            reply_content_fingerprint(
                language=arguments.language,
                text=arguments.text,
                command_fingerprint=claimed.command.canonical_fingerprint(),
                deadline_at=claimed.command.deadline_at,
            ),
            message.delivery_provenance.content_fingerprint,
        )
        self.assertEqual(
            claimed.command.revision_fence.expected_conversation_revision,
            message.delivery_provenance.minimum_conversation_revision,
        )
        self.assertEqual(
            receipt.before_conversation_revision,
            message.delivery_provenance.before_conversation_revision,
        )
        self.assertEqual(
            receipt.after_conversation_revision,
            message.delivery_provenance.after_conversation_revision,
        )

    def test_non_bson_same_millisecond_command_is_quarantined(self) -> None:
        database = _FakeDatabase()
        repository, record = _legacy_direct_enqueued(database)
        assert record.command is not None
        command = database["action_commands"].documents[0]["command"]
        assert isinstance(command, dict)
        meta = command["meta"]
        assert isinstance(meta, dict)
        meta["created_at"] = record.command.meta.created_at.replace(microsecond=249_456)

        self.assertIsNone(
            repository.claim_due_command(
                worker_id="worker-1",
                now=record.created_at + timedelta(seconds=1),
                lease_until=record.created_at + timedelta(seconds=1) + LEASE,
            )
        )
        self.assertEqual(
            OutboxEntryStatus.DEAD_LETTER.value,
            database["action_commands"].documents[0]["status"],
        )

    def test_v1_action_run_is_readable_but_its_command_is_quarantined(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        legacy_document = database["runs"].documents[0]
        legacy_document["schema_version"] = "1.0"
        legacy_document.pop("command")
        legacy_document.pop("reply_plan")

        legacy = run_record_from_document(legacy_document)
        self.assertEqual("1.0", legacy.schema_version)
        self.assertIsNotNone(legacy.fence.action_commit)
        self.assertIsNone(legacy.command)
        with self.assertRaises(TypeError):
            run_document_payload(legacy)

        self.assertIsNone(
            repository.claim_due_command(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )
        )
        command_document = database["action_commands"].documents[0]
        self.assertEqual(OutboxEntryStatus.DEAD_LETTER.value, command_document["status"])
        self.assertEqual(
            "legacy_command_requires_reconciliation",
            command_document["last_reason_code"],
        )
        self.assertEqual("command_ready", legacy_document["fence"]["status"])
        self.assertIsNone(
            repository.claim_due_command(
                worker_id="worker-2",
                now=NOW + timedelta(seconds=1),
                lease_until=NOW + LEASE,
            )
        )

    def test_orphan_command_without_run_is_terminally_quarantined(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        database["runs"].documents.clear()

        self.assertIsNone(
            repository.claim_due_command(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )
        )

        command_document = database["action_commands"].documents[0]
        self.assertEqual(OutboxEntryStatus.DEAD_LETTER.value, command_document["status"])
        self.assertEqual(
            "legacy_command_requires_reconciliation",
            command_document["last_reason_code"],
        )


class MongoOutboxLeaseTests(unittest.TestCase):
    def test_malformed_trace_sidecar_does_not_quarantine_a_command(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        document = database["action_commands"].documents[0]
        document["trace_context"] = {"trace_id": "private-malformed-value"}

        decoded = outbox_entry_from_document(document)
        claimed = repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        self.assertEqual(COMMAND, decoded.command)
        self.assertIsNone(decoded.trace_context)
        assert claimed is not None
        self.assertEqual(COMMAND, claimed.command)
        self.assertIsNone(claimed.trace_context)

    def test_a_claim_is_atomic_and_counts_its_attempt(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)

        first = repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        second = repository.claim_due_command(
            worker_id="worker-2",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        assert first is not None
        self.assertEqual(OutboxEntryStatus.LEASED, first.status)
        self.assertEqual("worker-1", first.lease_owner)
        self.assertEqual(1, first.attempt_count)
        self.assertIsNone(second)

    def test_a_command_that_is_not_yet_due_is_not_claimed(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(
            database,
            available_at=NOW + timedelta(seconds=5),
        )

        self.assertIsNone(
            repository.claim_due_command(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )
        )

    def test_an_expired_lease_is_reclaimed(self) -> None:
        repository = _enqueued(_FakeDatabase())
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        recovered = NOW + LEASE + timedelta(seconds=1)
        second = repository.claim_due_command(
            worker_id="worker-2",
            now=recovered,
            lease_until=recovered + LEASE,
        )

        assert second is not None
        self.assertEqual("worker-2", second.lease_owner)
        self.assertEqual(2, second.attempt_count)

    def test_a_lease_must_expire_after_it_is_taken(self) -> None:
        with self.assertRaises(ValueError):
            _enqueued(_FakeDatabase()).claim_due_command(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW,
            )

    def test_only_the_lease_holder_may_complete_release_or_dead_letter(self) -> None:
        repository = _enqueued(_FakeDatabase())
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        with self.assertRaises(OutboxLeaseConflict):
            repository.complete_with_receipt(
                command_id=COMMAND.command_id,
                worker_id="worker-2",
                receipt=_receipt(),
                completed_at=NOW,
            )
        with self.assertRaises(OutboxLeaseConflict):
            repository.release_for_retry(
                command_id=COMMAND.command_id,
                worker_id="worker-2",
                now=NOW,
                available_at=NOW + timedelta(seconds=1),
                reason_code="executor_failed",
            )
        with self.assertRaises(OutboxLeaseConflict):
            repository.dead_letter(
                command_id=COMMAND.command_id,
                worker_id="worker-2",
                now=NOW,
                reason_code="retry_budget_exhausted",
            )


class MongoOutboxCompletionTests(unittest.TestCase):
    def test_completion_persists_the_receipt_and_clears_the_lease(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        receipt = _receipt()

        entry = repository.complete_with_receipt(
            command_id=COMMAND.command_id,
            worker_id="worker-1",
            receipt=receipt,
            completed_at=NOW,
        )

        self.assertEqual(OutboxEntryStatus.COMPLETED, entry.status)
        self.assertEqual("receipt-1", entry.receipt_id)
        self.assertIsNone(entry.lease_owner)
        self.assertEqual(
            receipt,
            repository.find_receipt(idempotency_key=COMMAND.idempotency_key),
        )

    def test_a_replayed_receipt_write_is_absorbed(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        database["execution_receipts"].insert_one(
            receipt_document_payload(
                ExecutionReceiptRecord(
                    tenant_id="tenant-a",
                    run_id="run-1",
                    command_id=COMMAND.command_id,
                    receipt_id="receipt-1",
                    idempotency_key=COMMAND.idempotency_key,
                    receipt=_receipt(),
                    created_at=NOW,
                )
            )
        )

        entry = repository.complete_with_receipt(
            command_id=COMMAND.command_id,
            worker_id="worker-1",
            receipt=_receipt(),
            completed_at=NOW,
        )

        self.assertEqual(OutboxEntryStatus.COMPLETED, entry.status)
        self.assertEqual(1, len(database["execution_receipts"].documents))

    def test_a_rebound_receipt_key_fails_closed(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        original = _receipt()
        database["execution_receipts"].insert_one(
            receipt_document_payload(
                ExecutionReceiptRecord(
                    tenant_id="tenant-a",
                    run_id="run-1",
                    command_id=COMMAND.command_id,
                    receipt_id=original.receipt_id,
                    idempotency_key=COMMAND.idempotency_key,
                    receipt=original,
                    created_at=NOW,
                )
            )
        )
        drifted = original.model_copy(update={"result_code": "different_outcome"})

        with self.assertRaises(OutboxReceiptConflict):
            repository.complete_with_receipt(
                command_id=COMMAND.command_id,
                worker_id="worker-1",
                receipt=drifted,
                completed_at=NOW,
            )

        self.assertEqual(1, len(database["execution_receipts"].documents))

    def test_an_unknown_idempotency_key_has_no_receipt(self) -> None:
        self.assertIsNone(_repository().find_receipt(idempotency_key="nothing-here"))

    def test_a_receipt_from_another_tenant_is_refused(self) -> None:
        repository = _enqueued(_FakeDatabase())
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        foreign = _receipt().model_copy(
            update={"meta": _receipt().meta.model_copy(update={"tenant_id": "tenant-b"})}
        )

        with self.assertRaises(RepositoryContractError):
            repository.complete_with_receipt(
                command_id=COMMAND.command_id,
                worker_id="worker-1",
                receipt=foreign,
                completed_at=NOW,
            )

    def test_release_and_dead_letter_move_the_entry_out_of_its_lease(self) -> None:
        repository = _enqueued(_FakeDatabase())
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        released = repository.release_for_retry(
            command_id=COMMAND.command_id,
            worker_id="worker-1",
            now=NOW,
            available_at=NOW + timedelta(seconds=2),
            reason_code="executor_failed",
        )

        self.assertEqual(OutboxEntryStatus.PENDING, released.status)
        self.assertEqual(NOW + timedelta(seconds=2), released.available_at)
        self.assertIsNone(released.lease_owner)
        self.assertEqual("executor_failed", released.last_reason_code)

        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW + timedelta(seconds=2),
            lease_until=NOW + timedelta(seconds=32),
        )
        dead = repository.dead_letter(
            command_id=COMMAND.command_id,
            worker_id="worker-1",
            now=NOW + timedelta(seconds=2),
            reason_code="retry_budget_exhausted",
        )

        self.assertEqual(OutboxEntryStatus.DEAD_LETTER, dead.status)
        self.assertEqual("retry_budget_exhausted", dead.last_reason_code)


class MongoOutboxScopeTests(unittest.TestCase):
    def test_another_tenant_never_sees_this_tenants_command(self) -> None:
        database = _FakeDatabase()
        _enqueued(database)

        other = _repository(database, tenant_id="tenant-b")

        self.assertIsNone(
            other.claim_due_command(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )
        )
        self.assertIsNone(other.find_receipt(idempotency_key=COMMAND.idempotency_key))

    def test_malformed_storage_fails_closed(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        database["action_commands"].documents[0]["idempotency_key"] = "drifted"

        self.assertIsNone(
            repository.claim_due_command(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )
        )
        command_document = database["action_commands"].documents[0]
        self.assertEqual(OutboxEntryStatus.DEAD_LETTER.value, command_document["status"])
        self.assertEqual(
            "malformed_command_requires_reconciliation",
            command_document["last_reason_code"],
        )

    def test_malformed_command_id_is_quarantined_by_exact_mongo_identity(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        database["action_commands"].documents[0]["command_id"] = {"unsafe": True}

        self.assertIsNone(
            repository.claim_due_command(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )
        )

        command_document = database["action_commands"].documents[0]
        self.assertEqual(OutboxEntryStatus.DEAD_LETTER.value, command_document["status"])
        self.assertEqual(
            "malformed_command_requires_reconciliation",
            command_document["last_reason_code"],
        )


class MongoOutboxWorkerTests(unittest.TestCase):
    def test_the_worker_drives_a_command_through_the_durable_outbox(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        executor = _Executor(_receipt(ReceiptStatus.FAILED))
        worker = ActionOutboxWorker(
            repository,
            executor,
            worker_id="worker-1",
            lease_duration=LEASE,
        )

        outcome = worker.process_once(NOW)

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, outcome.disposition)
        self.assertEqual(1, executor.calls)

        idle = worker.process_once(NOW + timedelta(seconds=1))

        self.assertEqual(OutboxTickDisposition.IDLE, idle.disposition)
        self.assertEqual(1, executor.calls)

    def test_a_redelivered_command_replays_its_receipt(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        replayed_receipt = _receipt(ReceiptStatus.FAILED)
        executor = _Executor(replayed_receipt)
        worker = ActionOutboxWorker(
            repository,
            executor,
            worker_id="worker-1",
            lease_duration=LEASE,
        )
        claimed = repository.claim_due_command(
            worker_id="crashed-worker",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        assert claimed is not None
        database["execution_receipts"].insert_one(
            receipt_document_payload(
                ExecutionReceiptRecord(
                    tenant_id="tenant-a",
                    run_id=COMMAND.meta.run_id,
                    command_id=COMMAND.command_id,
                    receipt_id=replayed_receipt.receipt_id,
                    idempotency_key=COMMAND.idempotency_key,
                    receipt=replayed_receipt,
                    created_at=NOW,
                )
            )
        )
        # Simulate recovery after the mutation provenance became durable but
        # before the receipt/run/queue completion transaction began.
        database["action_commands"].documents[0].update(
            {
                "status": OutboxEntryStatus.PENDING.value,
                "receipt_id": None,
                "available_at": NOW,
                "lease_owner": None,
                "lease_until": None,
            }
        )

        outcome = worker.process_once(NOW + timedelta(seconds=1))

        self.assertEqual(OutboxTickDisposition.RECEIPT_REPLAYED, outcome.disposition)
        self.assertEqual(0, executor.calls)


if __name__ == "__main__":
    unittest.main()
