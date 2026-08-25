from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from intent_platform.application.outbox import (
    ActionOutboxWorker,
    OutboxCompletionProjectionError,
    OutboxContractError,
    OutboxEntryStatus,
    OutboxExecutionError,
    OutboxPermanentError,
    OutboxRetryableError,
    OutboxTickDisposition,
    OutboxTickOutcome,
)
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.storage.outbox_models import ActionOutboxEntry
from pydantic import ValidationError

from tests.unit.factories import NOW
from tests.unit.test_invariants import chain, receipt_for

COMMAND = chain().command
LEASE = timedelta(seconds=30)


def _entry(
    *,
    status: OutboxEntryStatus = OutboxEntryStatus.PENDING,
    attempt_count: int = 0,
    available_at: datetime = NOW,
    lease_owner: str | None = None,
    lease_until: datetime | None = None,
    receipt_id: str | None = None,
    last_reason_code: str | None = None,
    command: ActionCommand = COMMAND,
) -> ActionOutboxEntry:
    return ActionOutboxEntry(
        tenant_id="tenant-a",
        run_id="run-1",
        command_id=command.command_id,
        idempotency_key=command.idempotency_key,
        status=status,
        command=command,
        attempt_count=attempt_count,
        available_at=available_at,
        lease_owner=lease_owner,
        lease_until=lease_until,
        receipt_id=receipt_id,
        last_reason_code=last_reason_code,
        created_at=NOW,
        updated_at=NOW,
    )


class _InMemoryOutbox:
    """Faithful in-memory stand-in for the durable outbox contract."""

    def __init__(self, entry: ActionOutboxEntry | None = None) -> None:
        self.tenant_id = "tenant-a"
        self.entry = entry if entry is not None else _entry()
        self.receipts: dict[str, ExecutionReceipt] = {}
        self.claim_conflicts = 0
        self.receipt_lookup_conflicts = 0
        self.completion_conflicts = 0
        self.completion_projection_failures = 0
        self.completion_programmer_failures = 0
        self.release_conflicts = 0
        self.dead_letter_conflicts = 0

    def claim_due_command(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> ActionOutboxEntry | None:
        if self.claim_conflicts:
            self.claim_conflicts -= 1
            raise OutboxRetryableError("injected claim conflict")
        entry = self.entry
        if entry.available_at > now:
            return None
        claimable = entry.status == OutboxEntryStatus.PENDING or (
            entry.status == OutboxEntryStatus.LEASED
            and entry.lease_until is not None
            and entry.lease_until <= now
        )
        if not claimable:
            return None
        self.entry = entry.model_copy(
            update={
                "status": OutboxEntryStatus.LEASED,
                "lease_owner": worker_id,
                "lease_until": lease_until,
                "attempt_count": entry.attempt_count + 1,
                "updated_at": now,
            }
        )
        return self.entry

    def find_receipt(self, *, idempotency_key: object) -> ExecutionReceipt | None:
        if self.receipt_lookup_conflicts:
            self.receipt_lookup_conflicts -= 1
            raise OutboxRetryableError("injected receipt lookup conflict")
        return self.receipts.get(str(idempotency_key))

    def complete_with_receipt(
        self,
        *,
        command_id: object,
        worker_id: object,
        receipt: ExecutionReceipt,
        completed_at: datetime,
    ) -> ActionOutboxEntry:
        if self.completion_conflicts:
            self.completion_conflicts -= 1
            self.receipts.setdefault(receipt.idempotency_key, receipt)
            raise OutboxRetryableError("injected completion conflict")
        if self.completion_projection_failures:
            self.completion_projection_failures -= 1
            raise OutboxCompletionProjectionError(
                "injected completion projection failure"
            )
        if self.completion_programmer_failures:
            self.completion_programmer_failures -= 1
            raise AssertionError("injected programmer failure")
        self.receipts.setdefault(receipt.idempotency_key, receipt)
        self._assert_lease(worker_id, completed_at)
        self.entry = self.entry.model_copy(
            update={
                "status": OutboxEntryStatus.COMPLETED,
                "receipt_id": receipt.receipt_id,
                "last_reason_code": receipt.result_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": completed_at,
            }
        )
        return self.entry

    def release_for_retry(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> ActionOutboxEntry:
        if self.release_conflicts:
            self.release_conflicts -= 1
            raise OutboxRetryableError("injected release conflict")
        self._assert_lease(worker_id, now)
        self.entry = self.entry.model_copy(
            update={
                "status": OutboxEntryStatus.PENDING,
                "available_at": available_at,
                "last_reason_code": reason_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": now,
            }
        )
        return self.entry

    def dead_letter(
        self,
        *,
        command_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> ActionOutboxEntry:
        if self.dead_letter_conflicts:
            self.dead_letter_conflicts -= 1
            raise OutboxRetryableError("injected dead-letter conflict")
        self._assert_lease(worker_id, now)
        self.entry = self.entry.model_copy(
            update={
                "status": OutboxEntryStatus.DEAD_LETTER,
                "last_reason_code": reason_code,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": now,
            }
        )
        return self.entry

    def _assert_lease(self, worker_id: object, now: datetime) -> None:
        if (
            self.entry.status != OutboxEntryStatus.LEASED
            or self.entry.lease_owner != worker_id
            or self.entry.lease_until is None
            or self.entry.lease_until <= now
        ):
            raise OutboxRetryableError("lease is not held by this worker")


class _Executor:
    def __init__(
        self,
        *,
        receipt: ExecutionReceipt | None = None,
        failures: int = 0,
        permanent: bool = False,
    ) -> None:
        self._receipt = receipt
        self._failures = failures
        self._permanent = permanent
        self.calls = 0

    def execute(self, command: ActionCommand, *, now: datetime) -> ExecutionReceipt:
        self.calls += 1
        if self._permanent:
            raise OutboxPermanentError("executor rejected the command")
        if self._failures:
            self._failures -= 1
            raise OutboxExecutionError("executor is unavailable")
        if self._receipt is None:
            raise AssertionError("executor was not given a receipt to return")
        return self._receipt


def _receipt(status: ReceiptStatus = ReceiptStatus.COMPLETED) -> ExecutionReceipt:
    return receipt_for(
        COMMAND,
        status=status,
        after_revision=8 if status == ReceiptStatus.COMPLETED else 7,
    )


def _worker(
    repository: _InMemoryOutbox,
    executor: _Executor,
    *,
    worker_id: str = "worker-1",
    max_attempts: int = 3,
    base_retry_delay: timedelta = timedelta(seconds=1),
    max_retry_delay: timedelta = timedelta(seconds=60),
) -> ActionOutboxWorker:
    return ActionOutboxWorker(
        repository,
        executor,
        worker_id=worker_id,
        lease_duration=LEASE,
        base_retry_delay=base_retry_delay,
        max_retry_delay=max_retry_delay,
        max_attempts=max_attempts,
    )


class OutboxDispatchTests(unittest.TestCase):
    def test_a_due_command_is_leased_executed_and_completed(self) -> None:
        repository = _InMemoryOutbox()
        executor = _Executor(receipt=_receipt())

        outcome = _worker(repository, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, outcome.disposition)
        self.assertEqual("command-1", outcome.command_id)
        self.assertEqual(1, outcome.attempt_count)
        self.assertEqual(ReceiptStatus.COMPLETED, outcome.receipt_status)
        self.assertFalse(outcome.reconciliation_required)
        self.assertEqual(1, executor.calls)
        self.assertEqual(OutboxEntryStatus.COMPLETED, repository.entry.status)
        self.assertIsNone(repository.entry.lease_owner)

    def test_an_empty_or_not_yet_due_queue_is_idle(self) -> None:
        executor = _Executor(receipt=_receipt())
        pending = _InMemoryOutbox(_entry(available_at=NOW + timedelta(seconds=5)))

        outcome = _worker(pending, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.IDLE, outcome.disposition)
        self.assertIsNone(outcome.command_id)
        self.assertEqual(0, executor.calls)

    def test_a_leased_command_is_invisible_to_a_second_worker(self) -> None:
        repository = _InMemoryOutbox()
        first = _Executor(receipt=_receipt())
        second = _Executor(receipt=_receipt())

        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        outcome = _worker(repository, second, worker_id="worker-2").process_once(NOW)

        self.assertEqual(OutboxTickDisposition.IDLE, outcome.disposition)
        self.assertEqual(0, second.calls)
        self.assertEqual(0, first.calls)

    def test_an_expired_lease_is_recovered_by_another_worker(self) -> None:
        extended = COMMAND.model_copy(update={"deadline_at": NOW + timedelta(seconds=90)})
        repository = _InMemoryOutbox(_entry(command=extended))
        repository.claim_due_command(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )
        executor = _Executor(
            receipt=receipt_for(
                extended,
                status=ReceiptStatus.COMPLETED,
                after_revision=8,
            )
        )

        recovered = NOW + LEASE + timedelta(seconds=1)
        outcome = _worker(repository, executor, worker_id="worker-2").process_once(recovered)

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, outcome.disposition)
        self.assertEqual(2, outcome.attempt_count)
        self.assertEqual(1, executor.calls)

    def test_a_claim_conflict_yields_an_idle_tick_rather_than_a_crash(self) -> None:
        repository = _InMemoryOutbox()
        repository.claim_conflicts = 1
        executor = _Executor(receipt=_receipt())

        outcome = _worker(repository, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.IDLE, outcome.disposition)
        self.assertEqual(0, executor.calls)


class OutboxAtLeastOnceTests(unittest.TestCase):
    def test_an_existing_receipt_replays_instead_of_mutating_twice(self) -> None:
        repository = _InMemoryOutbox()
        repository.receipts[COMMAND.idempotency_key] = _receipt()
        executor = _Executor()

        outcome = _worker(repository, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RECEIPT_REPLAYED, outcome.disposition)
        self.assertEqual(ReceiptStatus.COMPLETED, outcome.receipt_status)
        self.assertEqual(0, executor.calls)
        self.assertEqual(OutboxEntryStatus.COMPLETED, repository.entry.status)

    def test_a_lost_completion_write_never_executes_the_command_twice(self) -> None:
        repository = _InMemoryOutbox()
        repository.completion_conflicts = 1
        executor = _Executor(receipt=_receipt())

        first = _worker(repository, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, first.disposition)
        self.assertEqual("completion_write_conflict", first.reason_code)
        self.assertEqual(1, executor.calls)

        second = _worker(repository, executor).process_once(first.retry_at or NOW)

        self.assertEqual(OutboxTickDisposition.RECEIPT_REPLAYED, second.disposition)
        self.assertEqual(1, executor.calls)
        self.assertEqual(OutboxEntryStatus.COMPLETED, repository.entry.status)

    def test_completion_conflict_at_execution_limit_retries_bookkeeping(self) -> None:
        repository = _InMemoryOutbox(_entry(attempt_count=2))
        repository.completion_conflicts = 1
        executor = _Executor(receipt=_receipt())
        worker = _worker(repository, executor, max_attempts=3)

        first = worker.process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, first.disposition)
        self.assertEqual("completion_write_conflict", first.reason_code)
        self.assertEqual(3, first.attempt_count)
        self.assertEqual(OutboxEntryStatus.PENDING, repository.entry.status)
        self.assertEqual(1, executor.calls)

        second = worker.process_once(first.retry_at or NOW)

        self.assertEqual(OutboxTickDisposition.RECEIPT_REPLAYED, second.disposition)
        self.assertEqual(4, second.attempt_count)
        self.assertEqual(OutboxEntryStatus.COMPLETED, repository.entry.status)
        self.assertEqual(1, executor.calls)

    def test_a_rejected_completion_projection_is_released_without_false_completion(self) -> None:
        repository = _InMemoryOutbox()
        repository.completion_projection_failures = 1
        executor = _Executor(receipt=_receipt())

        first = _worker(repository, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, first.disposition)
        self.assertEqual("completion_projection_failed", first.reason_code)
        self.assertEqual(NOW + timedelta(seconds=1), first.retry_at)
        self.assertEqual(OutboxEntryStatus.PENDING, repository.entry.status)
        self.assertIsNone(repository.entry.receipt_id)

        second = _worker(repository, executor).process_once(first.retry_at or NOW)

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, second.disposition)
        self.assertEqual(OutboxEntryStatus.COMPLETED, repository.entry.status)
        self.assertEqual(2, executor.calls)

    def test_completion_uses_authoritative_receipt_clock(self) -> None:
        repository = _InMemoryOutbox()
        receipt_at = NOW + timedelta(milliseconds=54)
        receipt = _receipt().model_copy(
            update={
                "meta": _receipt().meta.model_copy(update={"created_at": receipt_at})
            }
        )

        outcome = _worker(repository, _Executor(receipt=receipt)).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, outcome.disposition)
        self.assertEqual(OutboxEntryStatus.COMPLETED, repository.entry.status)
        self.assertEqual(receipt_at, repository.entry.updated_at)

    def test_receipt_at_lease_expiry_cannot_complete_or_release_from_stale_tick(self) -> None:
        repository = _InMemoryOutbox()
        receipt_at = NOW + LEASE
        receipt = _receipt().model_copy(
            update={
                "meta": _receipt().meta.model_copy(update={"created_at": receipt_at})
            }
        )

        outcome = _worker(repository, _Executor(receipt=receipt)).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual("lease_race", outcome.reason_code)
        self.assertEqual(receipt_at, outcome.retry_at)
        self.assertEqual(OutboxEntryStatus.LEASED, repository.entry.status)
        self.assertIsNone(repository.entry.receipt_id)

    def test_completion_projection_recovery_continues_past_execution_retry_limit(self) -> None:
        repository = _InMemoryOutbox(_entry(attempt_count=2))
        repository.completion_projection_failures = 1

        outcome = _worker(
            repository,
            _Executor(receipt=_receipt()),
            max_attempts=3,
        ).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual("completion_projection_failed", outcome.reason_code)
        self.assertEqual(OutboxEntryStatus.PENDING, repository.entry.status)
        self.assertIsNone(repository.entry.receipt_id)

    def test_an_unexpected_completion_programmer_error_is_not_swallowed(self) -> None:
        repository = _InMemoryOutbox()
        repository.completion_programmer_failures = 1

        with self.assertRaisesRegex(AssertionError, "injected programmer failure"):
            _worker(repository, _Executor(receipt=_receipt())).process_once(NOW)

    def test_an_ambiguous_receipt_completes_and_asks_for_reconciliation(self) -> None:
        repository = _InMemoryOutbox()
        executor = _Executor(receipt=_receipt(ReceiptStatus.AMBIGUOUS))

        outcome = _worker(repository, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, outcome.disposition)
        self.assertEqual(ReceiptStatus.AMBIGUOUS, outcome.receipt_status)
        self.assertTrue(outcome.reconciliation_required)
        self.assertEqual(OutboxEntryStatus.COMPLETED, repository.entry.status)

    def test_a_receipt_for_another_command_is_rejected(self) -> None:
        repository = _InMemoryOutbox()
        foreign = receipt_for(
            COMMAND,
            status=ReceiptStatus.COMPLETED,
            after_revision=8,
            idempotency_key="another-key",
        )
        repository.receipts[COMMAND.idempotency_key] = foreign

        with self.assertRaises(OutboxContractError):
            _worker(repository, _Executor()).process_once(NOW)


class OutboxRetryAndDeadLetterTests(unittest.TestCase):
    def test_a_failed_execution_backs_off_exponentially(self) -> None:
        delays = []
        repository = _InMemoryOutbox()
        executor = _Executor(failures=9)
        worker = _worker(repository, executor, max_attempts=4)

        clock = NOW
        for _ in range(3):
            outcome = worker.process_once(clock)
            self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, outcome.disposition)
            self.assertEqual("executor_failed", outcome.reason_code)
            assert outcome.retry_at is not None
            delays.append(outcome.retry_at - clock)
            clock = outcome.retry_at

        self.assertEqual(
            [timedelta(seconds=1), timedelta(seconds=2), timedelta(seconds=4)],
            delays,
        )

    def test_backoff_is_capped(self) -> None:
        repository = _InMemoryOutbox(_entry(attempt_count=9))
        executor = _Executor(failures=1)

        outcome = _worker(
            repository,
            executor,
            max_attempts=20,
            max_retry_delay=timedelta(seconds=5),
        ).process_once(NOW)

        self.assertEqual(NOW + timedelta(seconds=5), outcome.retry_at)

    def test_an_exhausted_retry_budget_dead_letters(self) -> None:
        repository = _InMemoryOutbox(_entry(attempt_count=3))
        executor = _Executor(failures=1)

        outcome = _worker(repository, executor, max_attempts=3).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.DEAD_LETTERED, outcome.disposition)
        self.assertEqual("retry_budget_exhausted", outcome.reason_code)
        self.assertEqual(OutboxEntryStatus.DEAD_LETTER, repository.entry.status)
        self.assertIsNone(outcome.retry_at)

    def test_a_dead_lettered_command_leaves_the_queue_for_good(self) -> None:
        repository = _InMemoryOutbox(_entry(attempt_count=3))
        _worker(repository, _Executor(failures=1), max_attempts=3).process_once(NOW)

        later = _worker(repository, _Executor(receipt=_receipt())).process_once(
            NOW + timedelta(minutes=5)
        )

        self.assertEqual(OutboxTickDisposition.IDLE, later.disposition)

    def test_a_rejected_command_dead_letters_without_retrying(self) -> None:
        repository = _InMemoryOutbox()
        executor = _Executor(permanent=True)

        outcome = _worker(repository, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.DEAD_LETTERED, outcome.disposition)
        self.assertEqual("executor_rejected_command", outcome.reason_code)
        self.assertEqual(1, executor.calls)

    def test_a_release_race_defers_to_the_current_lease(self) -> None:
        repository = _InMemoryOutbox()
        repository.release_conflicts = 1
        executor = _Executor(failures=1)

        outcome = _worker(repository, executor).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual("lease_race", outcome.reason_code)
        self.assertEqual(NOW + LEASE, outcome.retry_at)

    def test_a_receipt_lookup_conflict_is_released_for_bounded_retry(self) -> None:
        repository = _InMemoryOutbox()
        repository.receipt_lookup_conflicts = 1

        outcome = _worker(repository, _Executor(receipt=_receipt())).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual("receipt_lookup_conflict", outcome.reason_code)
        self.assertEqual(NOW + timedelta(seconds=1), outcome.retry_at)

    def test_a_dead_letter_write_conflict_recovers_at_the_lease_boundary(self) -> None:
        repository = _InMemoryOutbox()
        repository.dead_letter_conflicts = 1

        outcome = _worker(repository, _Executor(permanent=True)).process_once(NOW)

        self.assertEqual(OutboxTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual("dead_letter_write_conflict", outcome.reason_code)
        self.assertEqual(NOW + LEASE, outcome.retry_at)


class OutboxContractTests(unittest.TestCase):
    def test_worker_configuration_is_validated(self) -> None:
        repository = _InMemoryOutbox()
        executor = _Executor(receipt=_receipt())
        for kwargs in (
            {"lease_duration": timedelta(0)},
            {"base_retry_delay": timedelta(seconds=-1)},
            {"max_retry_delay": timedelta(milliseconds=1)},
            {"max_attempts": 0},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ActionOutboxWorker(
                    repository,
                    executor,
                    worker_id="worker-1",
                    **kwargs,
                )

    def test_an_idle_tick_cannot_identify_work(self) -> None:
        with self.assertRaises(ValidationError):
            OutboxTickOutcome(
                disposition=OutboxTickDisposition.IDLE,
                tenant_id="tenant-a",
                command_id="command-1",
            )

    def test_an_executed_tick_cannot_also_schedule_a_retry(self) -> None:
        with self.assertRaises(ValidationError):
            OutboxTickOutcome(
                disposition=OutboxTickDisposition.COMMAND_EXECUTED,
                tenant_id="tenant-a",
                run_id="run-1",
                command_id="command-1",
                attempt_count=1,
                receipt_status=ReceiptStatus.COMPLETED,
                retry_at=NOW,
            )

    def test_only_an_ambiguous_receipt_may_require_reconciliation(self) -> None:
        with self.assertRaises(ValidationError):
            OutboxTickOutcome(
                disposition=OutboxTickDisposition.COMMAND_EXECUTED,
                tenant_id="tenant-a",
                run_id="run-1",
                command_id="command-1",
                attempt_count=1,
                receipt_status=ReceiptStatus.COMPLETED,
                reconciliation_required=True,
            )

    def test_a_dead_letter_requires_a_reason_and_no_retry_time(self) -> None:
        with self.assertRaises(ValidationError):
            OutboxTickOutcome(
                disposition=OutboxTickDisposition.DEAD_LETTERED,
                tenant_id="tenant-a",
                run_id="run-1",
                command_id="command-1",
                attempt_count=1,
            )
        with self.assertRaises(ValidationError):
            OutboxTickOutcome(
                disposition=OutboxTickDisposition.DEAD_LETTERED,
                tenant_id="tenant-a",
                run_id="run-1",
                command_id="command-1",
                attempt_count=1,
                reason_code="retry_budget_exhausted",
                retry_at=NOW,
            )

    def test_the_envelope_must_carry_its_own_command_identity(self) -> None:
        stored = _entry().model_dump()
        for field, value in (
            ("command_id", "command-9"),
            ("idempotency_key", "another-key"),
            ("tenant_id", "tenant-b"),
            ("run_id", "run-2"),
        ):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                ActionOutboxEntry.model_validate(stored | {field: value})

    def test_lease_fields_move_together_and_only_while_leased(self) -> None:
        with self.assertRaises(ValidationError):
            _entry(lease_owner="worker-1")
        with self.assertRaises(ValidationError):
            _entry(
                status=OutboxEntryStatus.PENDING,
                lease_owner="worker-1",
                lease_until=NOW + LEASE,
            )
        with self.assertRaises(ValidationError):
            _entry(
                status=OutboxEntryStatus.LEASED,
                attempt_count=1,
                lease_owner="worker-1",
                lease_until=NOW,
            )

    def test_only_a_completed_entry_carries_a_receipt(self) -> None:
        with self.assertRaises(ValidationError):
            _entry(receipt_id="receipt-1")
        with self.assertRaises(ValidationError):
            _entry(status=OutboxEntryStatus.COMPLETED)
        with self.assertRaises(ValidationError):
            _entry(status=OutboxEntryStatus.DEAD_LETTER)


if __name__ == "__main__":
    unittest.main()
