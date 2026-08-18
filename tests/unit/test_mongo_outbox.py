from __future__ import annotations

import unittest
from datetime import timedelta

from intent_platform.application.outbox import (
    ActionOutboxWorker,
    OutboxEntryStatus,
    OutboxTickDisposition,
)
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.mongo_outbox import MongoActionOutboxRepository
from intent_platform.storage.outbox_codec import receipt_document_payload
from intent_platform.storage.outbox_models import (
    ExecutionReceiptRecord,
    MalformedOutboxStorage,
    OutboxIdempotencyConflict,
    OutboxLeaseConflict,
)

from tests.unit.factories import NOW
from tests.unit.test_invariants import chain, receipt_for
from tests.unit.test_mongo_ingress import _UNIQUE_KEYS, _FakeDatabase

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

COMMAND = chain().command
LEASE = timedelta(seconds=30)


def _repository(
    database: _FakeDatabase | None = None,
    *,
    tenant_id: str = "tenant-a",
) -> MongoActionOutboxRepository:
    return MongoActionOutboxRepository(
        database if database is not None else _FakeDatabase(),  # type: ignore[arg-type]
        tenant_id=tenant_id,
    )


def _enqueued(
    database: _FakeDatabase,
    *,
    command: ActionCommand = COMMAND,
) -> MongoActionOutboxRepository:
    repository = _repository(database)
    repository.enqueue(command, run_id="run-1", available_at=NOW, created_at=NOW)
    return repository


def _receipt(status: ReceiptStatus = ReceiptStatus.COMPLETED) -> ExecutionReceipt:
    return receipt_for(COMMAND, status=status, after_revision=8)


class _Executor:
    def __init__(self, receipt: ExecutionReceipt) -> None:
        self._receipt = receipt
        self.calls = 0

    def execute(self, command: ActionCommand, *, now: object) -> ExecutionReceipt:
        self.calls += 1
        return self._receipt


class MongoOutboxEnqueueTests(unittest.TestCase):
    def test_a_command_is_enqueued_pending_and_due(self) -> None:
        database = _FakeDatabase()

        entry = _repository(database).enqueue(
            COMMAND,
            run_id="run-1",
            available_at=NOW,
            created_at=NOW,
        )

        self.assertEqual(OutboxEntryStatus.PENDING, entry.status)
        self.assertEqual(COMMAND.command_id, entry.command_id)
        self.assertEqual(COMMAND.idempotency_key, entry.idempotency_key)
        self.assertEqual(0, entry.attempt_count)
        self.assertEqual(1, len(database["action_commands"].documents))

    def test_a_replayed_enqueue_returns_the_durable_original(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)

        replay = repository.enqueue(
            COMMAND,
            run_id="run-1",
            available_at=NOW + timedelta(seconds=10),
            created_at=NOW + timedelta(seconds=10),
        )

        self.assertEqual(NOW, replay.available_at)
        self.assertEqual(1, len(database["action_commands"].documents))

    def test_a_different_command_on_the_same_key_is_a_conflict(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        forged = COMMAND.model_copy(update={"deadline_at": NOW + timedelta(seconds=1)})

        with self.assertRaises(OutboxIdempotencyConflict):
            repository.enqueue(
                forged,
                run_id="run-1",
                available_at=NOW,
                created_at=NOW,
            )

    def test_enqueue_requires_a_strict_command(self) -> None:
        with self.assertRaises(RepositoryContractError):
            _repository().enqueue(
                COMMAND.model_dump(),  # type: ignore[arg-type]
                run_id="run-1",
                available_at=NOW,
                created_at=NOW,
            )


class MongoOutboxLeaseTests(unittest.TestCase):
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
        repository = _repository(database)
        repository.enqueue(
            COMMAND,
            run_id="run-1",
            available_at=NOW + timedelta(seconds=5),
            created_at=NOW,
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

    def test_an_unknown_idempotency_key_has_no_receipt(self) -> None:
        self.assertIsNone(_repository().find_receipt(idempotency_key="nothing-here"))

    def test_a_receipt_from_another_tenant_is_refused(self) -> None:
        repository = _enqueued(_FakeDatabase())
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        foreign = receipt_for(
            COMMAND,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
            tenant_id="tenant-b",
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
        _enqueued(database)
        database["action_commands"].documents[0]["idempotency_key"] = "drifted"

        with self.assertRaises(MalformedOutboxStorage):
            database and _repository(database).claim_due_command(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )


class MongoOutboxWorkerTests(unittest.TestCase):
    def test_the_worker_drives_a_command_through_the_durable_outbox(self) -> None:
        database = _FakeDatabase()
        repository = _enqueued(database)
        executor = _Executor(_receipt())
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
        executor = _Executor(_receipt())
        worker = ActionOutboxWorker(
            repository,
            executor,
            worker_id="worker-1",
            lease_duration=LEASE,
        )
        worker.process_once(NOW)

        # Simulate a lost completion write: the receipt is durable, the entry is not.
        database["action_commands"].documents[0].update(
            {
                "status": OutboxEntryStatus.PENDING.value,
                "receipt_id": None,
                "available_at": NOW,
            }
        )

        outcome = worker.process_once(NOW + timedelta(seconds=1))

        self.assertEqual(OutboxTickDisposition.RECEIPT_REPLAYED, outcome.disposition)
        self.assertEqual(1, executor.calls)


if __name__ == "__main__":
    unittest.main()
