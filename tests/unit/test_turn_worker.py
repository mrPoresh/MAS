from __future__ import annotations

import unittest
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from intent_platform.application.turn_worker import (
    TurnAssemblyRepository,
    TurnAssemblyRetryableError,
    TurnAssemblyRetryTarget,
    TurnAssemblyTickDisposition,
    TurnAssemblyTickOutcome,
    TurnAssemblyWorker,
    TurnWorkerContractError,
)
from intent_platform.domain.assembly import (
    TurnCandidate,
    append_message,
    snapshot_candidate,
    start_candidate,
)
from intent_platform.domain.context import MessageRecord, TurnSnapshot
from intent_platform.domain.enums import (
    MessageAssemblyDisposition,
    TurnAssemblyStatus,
    TurnCloseReason,
)
from intent_platform.domain.limits import ExecutionLimits
from pydantic import ValidationError

BASE = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


@dataclass
class FakeEvent:
    tenant_id: str
    event_id: str
    conversation_id: str
    due_at: datetime
    message: MessageRecord
    lease_owner: str | None = None
    lease_until: datetime | None = None
    completed: bool = False
    claim_count: int = 0


@dataclass
class FakeCandidateRecord:
    tenant_id: str
    conversation_id: str
    turn_id: str
    candidate: TurnCandidate
    next_due_at: datetime
    available_at: datetime
    lease_owner: str | None = None
    lease_until: datetime | None = None
    snapshot: TurnSnapshot | None = None


class FakeTurnAssemblyRepository:
    def __init__(self, tenant_id: str = "tenant-a") -> None:
        self.tenant_id = tenant_id
        self.events: list[FakeEvent] = []
        self.candidates: dict[str, FakeCandidateRecord] = {}
        self.snapshots: list[TurnSnapshot] = []
        self.apply_failures = 0
        self.event_release_failures = 0
        self.candidate_complete_failures = 0
        self.candidate_release_failures = 0
        self.event_claim_failures = 0
        self.candidate_claim_failures = 0
        self.malformed_apply = False
        self.cross_tenant_apply = False

    def add_message(
        self,
        sequence: int,
        *,
        received_at: datetime,
        text: str = "fragment",
        conversation_id: str = "conversation-1",
        tenant_id: str | None = None,
    ) -> None:
        scope = tenant_id or self.tenant_id
        record = MessageRecord(
            tenant_id=scope,
            message_id=f"message-{conversation_id}-{sequence}",
            conversation_id=conversation_id,
            source_event_id=f"source-{conversation_id}-{sequence}",
            sequence=sequence,
            text=text,
            received_at=received_at,
        )
        self.events.append(
            FakeEvent(
                tenant_id=scope,
                event_id=f"event-{conversation_id}-{sequence}",
                conversation_id=conversation_id,
                due_at=received_at,
                message=record,
            )
        )

    def claim_due_event(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> FakeEvent | None:
        if self.event_claim_failures:
            self.event_claim_failures -= 1
            raise TurnAssemblyRetryableError("event claim race")
        available = [
            event
            for event in self.events
            if not event.completed
            and event.due_at <= now
            and (event.lease_owner is None or event.lease_until is None or event.lease_until <= now)
        ]
        if not available:
            return None
        event = min(available, key=lambda item: (item.due_at, item.event_id))
        event.lease_owner = str(worker_id)
        event.lease_until = lease_until
        event.claim_count += 1
        return event

    def apply_leased_event(
        self,
        *,
        event_id: object,
        worker_id: object,
        observed_at: datetime,
        limits: ExecutionLimits | None = None,
    ) -> FakeCandidateRecord:
        if self.malformed_apply:
            raise ValueError("malformed canonical message")
        if self.apply_failures:
            self.apply_failures -= 1
            raise TurnAssemblyRetryableError("candidate CAS race")
        event = self._event(str(event_id))
        if (
            event.lease_owner != str(worker_id)
            or event.lease_until is None
            or event.lease_until <= observed_at
        ):
            raise TurnAssemblyRetryableError("event lease lost")
        pinned_limits = limits if limits is not None else ExecutionLimits()
        active = next(
            (
                item
                for item in self.candidates.values()
                if item.conversation_id == event.conversation_id
                and item.snapshot is None
                and item.candidate.status == TurnAssemblyStatus.OPEN
            ),
            None,
        )
        if active is None:
            target = self._start_record(
                event.message,
                observed_at=observed_at,
                limits=pinned_limits,
            )
        else:
            result = append_message(
                active.candidate,
                event.message,
                observed_at=observed_at,
            )
            if result.candidate is None:
                raise ValueError("assembly lost candidate")
            active.candidate = result.candidate
            active.next_due_at = _candidate_due_at(result.candidate)
            active.available_at = active.next_due_at
            if result.disposition == MessageAssemblyDisposition.ROLLOVER_REQUIRED:
                if result.unconsumed_message is None:
                    raise ValueError("rollover lost fragment")
                target = self._start_record(
                    result.unconsumed_message,
                    observed_at=observed_at,
                    limits=pinned_limits,
                )
            else:
                target = active
        event.completed = True
        event.lease_owner = None
        event.lease_until = None
        if self.cross_tenant_apply:
            target.tenant_id = "tenant-b"
        return target

    def release_event(
        self,
        *,
        event_id: object,
        worker_id: object,
        now: datetime,
        due_at: datetime,
    ) -> FakeEvent:
        if self.event_release_failures:
            self.event_release_failures -= 1
            raise TurnAssemblyRetryableError("event release race")
        event = self._event(str(event_id))
        self._require_event_lease(event, worker_id=str(worker_id), now=now)
        event.due_at = due_at
        event.lease_owner = None
        event.lease_until = None
        return event

    def claim_due_candidate(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> FakeCandidateRecord | None:
        if self.candidate_claim_failures:
            self.candidate_claim_failures -= 1
            raise TurnAssemblyRetryableError("candidate claim race")
        available = [
            record
            for record in self.candidates.values()
            if record.snapshot is None
            and record.available_at <= now
            and (
                record.lease_owner is None
                or record.lease_until is None
                or record.lease_until <= now
            )
        ]
        if not available:
            return None
        record = min(available, key=lambda item: (item.available_at, item.turn_id))
        record.lease_owner = str(worker_id)
        record.lease_until = lease_until
        return record

    def complete_with_turn(
        self,
        *,
        worker_id: object,
        candidate: TurnCandidate,
        snapshot: TurnSnapshot,
        completed_at: datetime,
    ) -> FakeCandidateRecord:
        if self.candidate_complete_failures:
            self.candidate_complete_failures -= 1
            raise TurnAssemblyRetryableError("candidate completion race")
        record = self.candidates[candidate.turn_id]
        self._require_candidate_lease(
            record,
            worker_id=str(worker_id),
            now=completed_at,
        )
        if snapshot_candidate(candidate) != snapshot:
            raise ValueError("snapshot mismatch")
        record.candidate = candidate
        record.next_due_at = _candidate_due_at(candidate)
        record.snapshot = snapshot
        record.lease_owner = None
        record.lease_until = None
        self.snapshots.append(snapshot)
        return record

    def release_candidate_lease(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        due_at: datetime,
    ) -> FakeCandidateRecord:
        if self.candidate_release_failures:
            self.candidate_release_failures -= 1
            raise TurnAssemblyRetryableError("candidate release race")
        record = self.candidates[str(turn_id)]
        self._require_candidate_lease(
            record,
            worker_id=str(worker_id),
            now=now,
        )
        record.available_at = due_at
        record.lease_owner = None
        record.lease_until = None
        return record

    def _start_record(
        self,
        message: MessageRecord,
        *,
        observed_at: datetime,
        limits: ExecutionLimits,
    ) -> FakeCandidateRecord:
        result = start_candidate(
            message,
            turn_id=f"turn-{message.conversation_id}-{message.sequence}",
            observed_at=observed_at,
            limits=limits,
        )
        if result.candidate is None:
            raise ValueError("oversize message")
        candidate = result.candidate
        record = FakeCandidateRecord(
            tenant_id=candidate.tenant_id,
            conversation_id=candidate.conversation_id,
            turn_id=candidate.turn_id,
            candidate=candidate,
            next_due_at=_candidate_due_at(candidate),
            available_at=_candidate_due_at(candidate),
        )
        self.candidates[record.turn_id] = record
        return record

    def _event(self, event_id: str) -> FakeEvent:
        return next(event for event in self.events if event.event_id == event_id)

    @staticmethod
    def _require_event_lease(
        event: FakeEvent,
        *,
        worker_id: str,
        now: datetime,
    ) -> None:
        if (
            event.lease_owner != worker_id
            or event.lease_until is None
            or event.lease_until <= now
        ):
            raise TurnAssemblyRetryableError("event lease lost")

    @staticmethod
    def _require_candidate_lease(
        record: FakeCandidateRecord,
        *,
        worker_id: str,
        now: datetime,
    ) -> None:
        if (
            record.lease_owner != worker_id
            or record.lease_until is None
            or record.lease_until <= now
        ):
            raise TurnAssemblyRetryableError("candidate lease lost")


def _candidate_due_at(candidate: TurnCandidate) -> datetime:
    if candidate.status == TurnAssemblyStatus.OPEN:
        return min(candidate.quiet_due_at, candidate.hard_due_at)
    assert candidate.closed_at is not None
    return candidate.closed_at


def worker(
    repository: TurnAssemblyRepository,
    *,
    worker_id: str = "worker-1",
    limits: ExecutionLimits | None = None,
    lease_seconds: int = 5,
    retry_seconds: int = 1,
) -> TurnAssemblyWorker:
    return TurnAssemblyWorker(
        repository,
        worker_id=worker_id,
        limits=limits,
        lease_duration=timedelta(seconds=lease_seconds),
        retry_delay=timedelta(seconds=retry_seconds),
    )


class WorkerHappyPathTests(unittest.TestCase):
    def test_restart_preserves_two_fragments_as_one_turn(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE, text="when payout")
        repository.add_message(
            2,
            received_at=BASE + timedelta(seconds=1),
            text="and bonus?",
        )

        first = worker(repository).process_once(BASE)
        second = worker(repository, worker_id="worker-after-restart").process_once(
            BASE + timedelta(seconds=1)
        )
        completed = worker(repository, worker_id="worker-after-restart").process_once(
            BASE + timedelta(seconds=3)
        )

        self.assertEqual(TurnAssemblyTickDisposition.EVENT_APPLIED, first.disposition)
        self.assertEqual(TurnAssemblyTickDisposition.EVENT_APPLIED, second.disposition)
        self.assertEqual(TurnAssemblyTickDisposition.TURN_COMPLETED, completed.disposition)
        self.assertEqual(1, len(repository.snapshots))
        snapshot = repository.snapshots[0]
        self.assertEqual(
            ("message-conversation-1-1", "message-conversation-1-2"),
            snapshot.message_ids,
        )
        self.assertEqual("when payout\nand bonus?", snapshot.text)
        self.assertEqual(TurnCloseReason.QUIET_WINDOW, snapshot.close_reason)

    def test_continuous_fragments_close_at_the_hard_deadline(self) -> None:
        repository = FakeTurnAssemblyRepository()
        for sequence, seconds in ((1, 0), (2, 1.5), (3, 3), (4, 4.5), (5, 6), (6, 7)):
            repository.add_message(
                sequence,
                received_at=BASE + timedelta(seconds=seconds),
            )
        assembly_worker = worker(repository)
        for seconds in (0, 1.5, 3, 4.5, 6, 7):
            outcome = assembly_worker.process_once(BASE + timedelta(seconds=seconds))
            self.assertEqual(TurnAssemblyTickDisposition.EVENT_APPLIED, outcome.disposition)

        completed = assembly_worker.process_once(BASE + timedelta(seconds=8))
        self.assertEqual(TurnAssemblyTickDisposition.TURN_COMPLETED, completed.disposition)
        self.assertEqual(TurnCloseReason.HARD_WINDOW, repository.snapshots[0].close_reason)
        self.assertEqual(BASE + timedelta(seconds=8), repository.snapshots[0].closed_at)

    def test_limit_closed_candidate_completes_on_the_next_tick(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE)
        assembly_worker = worker(
            repository,
            limits=ExecutionLimits(max_messages=1),
        )

        applied = assembly_worker.process_once(BASE)
        completed = assembly_worker.process_once(BASE)

        self.assertEqual(TurnAssemblyTickDisposition.EVENT_APPLIED, applied.disposition)
        self.assertEqual(TurnAssemblyTickDisposition.TURN_COMPLETED, completed.disposition)
        self.assertEqual(TurnCloseReason.MESSAGE_LIMIT, repository.snapshots[0].close_reason)

    def test_event_has_priority_over_an_already_due_candidate(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE, conversation_id="conversation-1")
        repository.add_message(
            1,
            received_at=BASE + timedelta(seconds=2),
            conversation_id="conversation-2",
        )
        assembly_worker = worker(repository)
        assembly_worker.process_once(BASE)

        outcome = assembly_worker.process_once(BASE + timedelta(seconds=2))

        self.assertEqual(TurnAssemblyTickDisposition.EVENT_APPLIED, outcome.disposition)
        self.assertEqual("conversation-2", outcome.conversation_id)
        self.assertEqual([], repository.snapshots)

    def test_empty_repository_is_idle_and_does_not_sleep(self) -> None:
        outcome = worker(FakeTurnAssemblyRepository()).process_once(BASE)
        self.assertEqual(TurnAssemblyTickDisposition.IDLE, outcome.disposition)
        self.assertEqual("tenant-a", outcome.tenant_id)


class WorkerRetryTests(unittest.TestCase):
    def test_pending_event_is_released_and_retried_at_deterministic_time(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE)
        repository.apply_failures = 1
        assembly_worker = worker(repository, retry_seconds=2)

        retry = assembly_worker.process_once(BASE)
        before_due = assembly_worker.process_once(BASE + timedelta(seconds=1))
        applied = assembly_worker.process_once(BASE + timedelta(seconds=2))

        self.assertEqual(TurnAssemblyTickDisposition.RETRY_SCHEDULED, retry.disposition)
        self.assertEqual(TurnAssemblyRetryTarget.EVENT, retry.retry_target)
        self.assertEqual(BASE + timedelta(seconds=2), retry.retry_at)
        self.assertEqual("event_apply_conflict", retry.reason_code)
        self.assertEqual(TurnAssemblyTickDisposition.IDLE, before_due.disposition)
        self.assertEqual(TurnAssemblyTickDisposition.EVENT_APPLIED, applied.disposition)
        self.assertEqual(2, repository.events[0].claim_count)

    def test_event_release_race_falls_back_to_lease_expiry(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE)
        repository.apply_failures = 1
        repository.event_release_failures = 1

        retry = worker(repository, worker_id="worker-1").process_once(BASE)
        still_leased = worker(repository, worker_id="worker-2").process_once(
            BASE + timedelta(seconds=4)
        )
        recovered = worker(repository, worker_id="worker-2").process_once(
            BASE + timedelta(seconds=5)
        )

        self.assertEqual("event_lease_race", retry.reason_code)
        self.assertEqual(BASE + timedelta(seconds=5), retry.retry_at)
        self.assertEqual(TurnAssemblyTickDisposition.IDLE, still_leased.disposition)
        self.assertEqual(TurnAssemblyTickDisposition.EVENT_APPLIED, recovered.disposition)

    def test_candidate_completion_and_release_race_recovers_after_lease_expiry(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE)
        worker(repository).process_once(BASE)
        repository.candidate_complete_failures = 1
        repository.candidate_release_failures = 1

        retry = worker(repository, worker_id="worker-1").process_once(
            BASE + timedelta(seconds=2)
        )
        still_leased = worker(repository, worker_id="worker-2").process_once(
            BASE + timedelta(seconds=6)
        )
        recovered = worker(repository, worker_id="worker-2").process_once(
            BASE + timedelta(seconds=7)
        )

        self.assertEqual(TurnAssemblyRetryTarget.CANDIDATE, retry.retry_target)
        self.assertEqual("candidate_lease_race", retry.reason_code)
        self.assertEqual(BASE + timedelta(seconds=7), retry.retry_at)
        self.assertEqual(TurnAssemblyTickDisposition.IDLE, still_leased.disposition)
        self.assertEqual(TurnAssemblyTickDisposition.TURN_COMPLETED, recovered.disposition)

    def test_candidate_completion_conflict_is_released_for_bounded_retry(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE)
        assembly_worker = worker(repository)
        assembly_worker.process_once(BASE)
        repository.candidate_complete_failures = 1

        retry = assembly_worker.process_once(BASE + timedelta(seconds=2))
        before_due = assembly_worker.process_once(BASE + timedelta(seconds=2.5))
        completed = assembly_worker.process_once(BASE + timedelta(seconds=3))

        self.assertEqual("candidate_complete_conflict", retry.reason_code)
        self.assertEqual(BASE + timedelta(seconds=3), retry.retry_at)
        self.assertEqual(TurnAssemblyTickDisposition.IDLE, before_due.disposition)
        self.assertEqual(TurnAssemblyTickDisposition.TURN_COMPLETED, completed.disposition)

    def test_claim_race_returns_poll_retry_without_claimed_resource(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.event_claim_failures = 1
        outcome = worker(repository).process_once(BASE)
        self.assertEqual(TurnAssemblyRetryTarget.POLL, outcome.retry_target)
        self.assertEqual("event_claim_conflict", outcome.reason_code)
        self.assertEqual(BASE + timedelta(seconds=1), outcome.retry_at)


class WorkerBoundaryTests(unittest.TestCase):
    def test_cross_tenant_event_is_rejected_before_application(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE, tenant_id="tenant-b")
        with self.assertRaises(TurnWorkerContractError):
            worker(repository).process_once(BASE)
        self.assertFalse(repository.events[0].completed)

    def test_cross_tenant_candidate_result_is_rejected(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE)
        repository.cross_tenant_apply = True
        with self.assertRaises(TurnWorkerContractError):
            worker(repository).process_once(BASE)

    def test_malformed_contract_error_is_not_reported_as_retry_or_success(self) -> None:
        repository = FakeTurnAssemblyRepository()
        repository.add_message(1, received_at=BASE)
        repository.malformed_apply = True
        with self.assertRaisesRegex(ValueError, "malformed canonical message"):
            worker(repository).process_once(BASE)

    def test_worker_rejects_naive_clock_and_invalid_durations(self) -> None:
        repository = FakeTurnAssemblyRepository()
        with self.assertRaises(ValueError):
            worker(repository).process_once(datetime(2026, 8, 17, 12, 0))
        with self.assertRaises(ValueError):
            TurnAssemblyWorker(
                repository,
                worker_id="worker-1",
                lease_duration=timedelta(0),
            )

    def test_tick_outcome_shape_is_strict(self) -> None:
        with self.assertRaises(ValidationError):
            TurnAssemblyTickOutcome(
                disposition=TurnAssemblyTickDisposition.IDLE,
                tenant_id="tenant-a",
                event_id="unexpected",
            )
        with self.assertRaises(ValidationError):
            TurnAssemblyTickOutcome(
                disposition=TurnAssemblyTickDisposition.EVENT_APPLIED,
                tenant_id="tenant-a",
                conversation_id="conversation-1",
                event_id="event-1",
                turn_id="turn-1",
                retry_target=TurnAssemblyRetryTarget.EVENT,
            )


if __name__ == "__main__":
    unittest.main()
