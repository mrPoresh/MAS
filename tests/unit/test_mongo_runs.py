from __future__ import annotations

import copy
import unittest
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from intent_platform.application.run_launch_worker import (
    RunConversation,
    RunLaunchTickDisposition,
    RunLaunchWorker,
)
from intent_platform.application.turn_run_launcher import RunSubject, TurnRunLauncher
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.context import RunContext, TurnSnapshot
from intent_platform.domain.enums import RunStatus
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.ingress_codec import turn_snapshot_document_payload
from intent_platform.storage.mongo_run_budget import MongoRunBudget
from intent_platform.storage.mongo_runs import MongoSealedTurnRepository
from intent_platform.storage.run_models import (
    MalformedRunStorage,
    SealedTurnLeaseConflict,
    SealedTurnRecord,
)
from pydantic import ValidationError

from tests.unit.test_action_pipeline import _context
from tests.unit.test_run_launch_worker import _Budgets
from tests.unit.test_turn_run_launcher import (
    NOW,
    _RuntimeFactory,
    _ScriptedRevisions,
    _snapshot,
)

TENANT = "tenant-a"
LEASE = timedelta(seconds=60)


class _DuplicateKeyError(RuntimeError):
    code = 11000


class _Collection:
    def __init__(self, name: str, unique: tuple[tuple[str, ...], ...] = ()) -> None:
        self.name = name
        self.unique = unique
        self.documents: list[dict[str, Any]] = []

    def find_one(self, query: Mapping[str, Any]) -> dict[str, Any] | None:
        return next((item for item in self.documents if _matches(item, query)), None)

    def insert_one(self, document: Mapping[str, Any]) -> object:
        candidate = copy.deepcopy(dict(document))
        for fields in self.unique:
            key = tuple(_field(candidate, field) for field in fields)
            if any(
                tuple(_field(item, field) for field in fields) == key
                for item in self.documents
            ):
                raise _DuplicateKeyError(f"duplicate {self.name} {fields}")
        self.documents.append(candidate)
        return object()

    def find_one_and_update(
        self,
        query: Mapping[str, Any],
        update: Mapping[str, Any],
        *,
        sort: list[tuple[str, int]] | None = None,
        return_document: bool = False,
    ) -> dict[str, Any] | None:
        matches = [item for item in self.documents if _matches(item, query)]
        if sort:
            for field, direction in reversed(sort):
                matches.sort(key=lambda item: str(_field(item, field)), reverse=direction < 0)
        if not matches:
            return None
        document = matches[0]
        for field, value in update.get("$set", {}).items():
            document[field] = value
        for field, value in update.get("$inc", {}).items():
            document[field] = int(document.get(field, 0) or 0) + int(value)
        return copy.deepcopy(document) if return_document else document


class _Database:
    def __init__(self) -> None:
        self.collections = {
            "turn_snapshots": _Collection("turn_snapshots", (("tenant_id", "turn_id"),)),
            "runs": _Collection(
                "runs",
                (("tenant_id", "run_id"), ("tenant_id", "turn_id")),
            ),
            "run_budgets": _Collection(
                "run_budgets",
                (("tenant_id", "run_id"),),
            ),
        }

    def __getitem__(self, name: str) -> _Collection:
        return self.collections[name]


def _field(document: Mapping[str, Any], path: str) -> Any:
    value: Any = document
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def _matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    for field, expected in query.items():
        if field in ("$and", "$or"):
            if not isinstance(expected, list):
                return False
            results = [_matches(document, item) for item in expected]
            if field == "$and" and not all(results):
                return False
            if field == "$or" and not any(results):
                return False
            continue
        actual = _field(document, field)
        if isinstance(expected, Mapping):
            for operator, boundary in expected.items():
                if operator == "$gt" and not (actual is not None and actual > boundary):
                    return False
                if operator == "$lte" and not (actual is not None and actual <= boundary):
                    return False
        elif actual != expected:
            return False
    return True


def _seed(database: _Database, snapshot: TurnSnapshot | None = None) -> TurnSnapshot:
    sealed = snapshot if snapshot is not None else _snapshot()
    document = turn_snapshot_document_payload(sealed)
    document["_id"] = {"tenant_id": sealed.tenant_id, "turn_id": sealed.turn_id}
    database["turn_snapshots"].insert_one(document)
    return sealed


def _repository(database: _Database, *, tenant_id: str = TENANT) -> MongoSealedTurnRepository:
    return MongoSealedTurnRepository(database, tenant_id=tenant_id)  # type: ignore[arg-type]


def _prepared() -> tuple[RunContext, ActiveRunFence]:
    context = _context()
    fence = ActiveRunFence(
        tenant_id=TENANT,
        conversation_id=context.conversation_id,
        turn_id=context.turn_id,
        run_id=context.run_id,
        run_revision=0,
        conversation_revision=context.conversation_revision,
        turn_high_watermark=context.conversation_revision,
        status=RunStatus.CREATED,
    )
    return context, fence


class SealedTurnClaimTests(unittest.TestCase):
    def test_a_freshly_sealed_turn_has_no_dispatch_state_and_is_claimable(self) -> None:
        database = _Database()
        _seed(database)
        repository = _repository(database)

        claimed = repository.claim_sealed_turn(
            worker_id="worker-1",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        assert claimed is not None
        self.assertEqual("worker-1", claimed.lease_owner)
        self.assertEqual(1, claimed.attempt_count)
        self.assertIsNone(claimed.run_id)
        self.assertEqual("turn-1", claimed.snapshot.turn_id)
        self.assertEqual(2, claimed.snapshot.conversation_revision)

    def test_a_leased_turn_is_invisible_to_a_second_worker(self) -> None:
        database = _Database()
        _seed(database)
        repository = _repository(database)
        repository.claim_sealed_turn(worker_id="worker-1", now=NOW, lease_until=NOW + LEASE)

        second = repository.claim_sealed_turn(
            worker_id="worker-2",
            now=NOW,
            lease_until=NOW + LEASE,
        )

        self.assertIsNone(second)

    def test_an_expired_lease_is_reclaimed_and_counts_the_attempt(self) -> None:
        database = _Database()
        _seed(database)
        repository = _repository(database)
        repository.claim_sealed_turn(worker_id="worker-1", now=NOW, lease_until=NOW + LEASE)

        recovered = NOW + LEASE + timedelta(seconds=1)
        second = repository.claim_sealed_turn(
            worker_id="worker-2",
            now=recovered,
            lease_until=recovered + LEASE,
        )

        assert second is not None
        self.assertEqual("worker-2", second.lease_owner)
        self.assertEqual(2, second.attempt_count)

    def test_an_empty_queue_returns_nothing(self) -> None:
        self.assertIsNone(
            _repository(_Database()).claim_sealed_turn(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )
        )

    def test_another_tenant_never_sees_this_turn(self) -> None:
        database = _Database()
        _seed(database)

        self.assertIsNone(
            _repository(database, tenant_id="tenant-b").claim_sealed_turn(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )
        )

    def test_a_lease_must_expire_after_it_is_taken(self) -> None:
        database = _Database()
        _seed(database)

        with self.assertRaises(ValueError):
            _repository(database).claim_sealed_turn(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW,
            )

    def test_malformed_storage_fails_closed(self) -> None:
        database = _Database()
        _seed(database)
        database["turn_snapshots"].documents[0]["message_ids"] = "message-1"

        with self.assertRaises(MalformedRunStorage):
            _repository(database).claim_sealed_turn(
                worker_id="worker-1",
                now=NOW,
                lease_until=NOW + LEASE,
            )


class RunRecordTests(unittest.TestCase):
    def _claimed(self, database: _Database) -> MongoSealedTurnRepository:
        _seed(database)
        repository = _repository(database)
        repository.claim_sealed_turn(worker_id="worker-1", now=NOW, lease_until=NOW + LEASE)
        return repository

    def test_a_run_is_persisted_with_its_context_and_fence(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()

        stamped = repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="read_only_run_completed",
            now=NOW,
        )

        self.assertEqual(context.run_id, stamped.run_id)
        self.assertIsNone(stamped.lease_owner)
        stored = repository.get_run(run_id=context.run_id)
        assert stored is not None
        self.assertEqual(context, stored.context)
        self.assertEqual(fence, stored.fence)
        self.assertEqual("read_only_run_completed", stored.reason_code)

    def test_a_run_record_cannot_share_a_collection_with_its_budget(self) -> None:
        # The budget is opened before the run starts; the record is written at
        # the end. Sharing a collection puts the budget under the unique
        # (tenant_id, turn_id) index the record needs, so writing the record
        # raises a duplicate key that record_run reads as a redelivery and
        # discards - and the run disappears while the turn claims to have one.
        def record(collection: str) -> MongoSealedTurnRepository:
            database = _Database()
            repository = self._claimed(database)
            context, fence = _prepared()
            MongoRunBudget(
                database[collection],  # type: ignore[arg-type]
                tenant_id=TENANT,
            ).initialize_run(context, NOW)
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="read_only_run_completed",
                now=NOW,
            )
            return repository

        run_id = _prepared()[0].run_id
        stored = record("run_budgets").get_run(run_id=run_id)
        assert stored is not None
        self.assertEqual("read_only_run_completed", stored.reason_code)

        # Shared, the reader finds the budget where the record should be: the
        # turn claims a run that cannot be read at all.
        with self.assertRaises(MalformedRunStorage):
            record("runs").get_run(run_id=run_id)

    def test_relaunching_the_same_sealed_turn_creates_no_second_run(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="read_only_run_completed",
            now=NOW,
        )

        # The turn is now stamped, so it can never be claimed again.
        self.assertIsNone(
            repository.claim_sealed_turn(
                worker_id="worker-2",
                now=NOW + timedelta(minutes=5),
                lease_until=NOW + timedelta(minutes=6),
            )
        )
        self.assertEqual(1, len(database["runs"].documents))

    def test_a_duplicate_run_write_is_absorbed_rather_than_forking(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="read_only_run_completed",
            now=NOW,
        )
        # Simulate a lost stamp: the run is durable, the snapshot is not marked.
        database["turn_snapshots"].documents[0].update(
            {"run_id": None, "lease_owner": "worker-1", "lease_until": NOW + LEASE}
        )

        stamped = repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="read_only_run_completed",
            now=NOW,
        )

        self.assertEqual(context.run_id, stamped.run_id)
        self.assertEqual(1, len(database["runs"].documents))

    def test_only_the_lease_holder_may_record_or_release(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()

        with self.assertRaises(SealedTurnLeaseConflict):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-2",
                context=context,
                fence=fence,
                reason_code="read_only_run_completed",
                now=NOW,
            )
        with self.assertRaises(SealedTurnLeaseConflict):
            repository.release_for_retry(
                turn_id=context.turn_id,
                worker_id="worker-2",
                now=NOW,
                available_at=NOW + timedelta(seconds=5),
                reason_code="run_launch_error",
            )

    def test_a_release_makes_the_turn_claimable_again_after_its_delay(self) -> None:
        database = _Database()
        repository = self._claimed(database)

        released = repository.release_for_retry(
            turn_id="turn-1",
            worker_id="worker-1",
            now=NOW,
            available_at=NOW + timedelta(seconds=5),
            reason_code="run_launch_error",
        )

        self.assertIsNone(released.lease_owner)
        self.assertEqual("run_launch_error", released.last_reason_code)
        self.assertIsNone(
            repository.claim_sealed_turn(
                worker_id="worker-2",
                now=NOW + timedelta(seconds=1),
                lease_until=NOW + timedelta(seconds=61),
            )
        )
        self.assertIsNotNone(
            repository.claim_sealed_turn(
                worker_id="worker-2",
                now=NOW + timedelta(seconds=5),
                lease_until=NOW + timedelta(seconds=65),
            )
        )

    def test_a_dead_lettered_turn_never_returns_to_the_queue(self) -> None:
        database = _Database()
        repository = self._claimed(database)

        retired = repository.dead_letter(
            turn_id="turn-1",
            worker_id="worker-1",
            now=NOW,
            reason_code="launch_budget_exhausted",
        )

        self.assertIsNotNone(retired.dead_lettered_at)
        self.assertIsNone(retired.lease_owner)
        self.assertEqual("launch_budget_exhausted", retired.last_reason_code)
        # It stays "never launched" forever, so only the stamp can hold it back.
        self.assertIsNone(
            repository.claim_sealed_turn(
                worker_id="worker-2",
                now=NOW + timedelta(days=1),
                lease_until=NOW + timedelta(days=1, seconds=60),
            )
        )

    def test_only_the_lease_holder_may_dead_letter(self) -> None:
        database = _Database()
        repository = self._claimed(database)

        with self.assertRaises(SealedTurnLeaseConflict):
            repository.dead_letter(
                turn_id="turn-1",
                worker_id="worker-2",
                now=NOW,
                reason_code="launch_budget_exhausted",
            )

    def test_a_context_from_another_turn_or_tenant_is_refused(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()

        with self.assertRaises(RepositoryContractError):
            repository.record_run(
                turn_id="turn-9",
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="read_only_run_completed",
                now=NOW,
            )
        with self.assertRaises(RepositoryContractError):
            _repository(database, tenant_id="tenant-b").record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="read_only_run_completed",
                now=NOW,
            )

    def test_an_unknown_run_is_absent_not_an_error(self) -> None:
        self.assertIsNone(_repository(_Database()).get_run(run_id="run-missing"))


class SealedTurnContractTests(unittest.TestCase):
    def test_the_envelope_scope_must_match_its_snapshot(self) -> None:
        snapshot = _snapshot()
        with self.assertRaises(ValidationError):
            SealedTurnRecord(
                tenant_id="tenant-b",
                conversation_id=snapshot.conversation_id,
                turn_id=snapshot.turn_id,
                snapshot=snapshot,
            )

    def test_a_launched_turn_cannot_retain_a_lease(self) -> None:
        snapshot = _snapshot()
        with self.assertRaises(ValidationError):
            SealedTurnRecord(
                tenant_id=snapshot.tenant_id,
                conversation_id=snapshot.conversation_id,
                turn_id=snapshot.turn_id,
                snapshot=snapshot,
                run_id="run-1",
                attempt_count=1,
                lease_owner="worker-1",
                lease_until=NOW + LEASE,
            )

    def test_a_dead_lettered_turn_holds_no_lease_and_no_run(self) -> None:
        snapshot = _snapshot()
        base: dict[str, Any] = {
            "tenant_id": snapshot.tenant_id,
            "conversation_id": snapshot.conversation_id,
            "turn_id": snapshot.turn_id,
            "snapshot": snapshot,
            "dead_lettered_at": NOW,
        }
        for contradiction in (
            {"lease_owner": "worker-1", "lease_until": NOW + LEASE, "attempt_count": 1},
            {"run_id": "run-1"},
        ):
            with (
                self.subTest(contradiction=contradiction),
                self.assertRaises(ValidationError),
            ):
                SealedTurnRecord(**{**base, **contradiction})

    def test_lease_fields_move_together(self) -> None:
        snapshot = _snapshot()
        with self.assertRaises(ValidationError):
            SealedTurnRecord(
                tenant_id=snapshot.tenant_id,
                conversation_id=snapshot.conversation_id,
                turn_id=snapshot.turn_id,
                snapshot=snapshot,
                attempt_count=1,
                lease_owner="worker-1",
            )


class WorkerOverMongoTests(unittest.TestCase):
    """The Mongo repository must satisfy the worker port, not merely resemble it."""

    def test_the_worker_launches_a_sealed_turn_and_records_its_run(self) -> None:
        database = _Database()
        _seed(database)
        repository = _repository(database)

        class _Conversations:
            def conversation_for(
                self,
                *,
                tenant_id: str,
                conversation_id: str,
            ) -> RunConversation:
                return RunConversation(
                    subject=RunSubject(
                        tenant_id=tenant_id,
                        subject_id="user-1",
                        revision=7,
                    ),
                    language="ru",
                )

        worker = RunLaunchWorker(
            repository,
            launcher=TurnRunLauncher(
                runtimes=_RuntimeFactory(),
                dependency_lock_factory=_default_lock,
                revisions=_ScriptedRevisions(2),
            ),
            conversations=_Conversations(),
            budgets=_Budgets(),
            worker_id="worker-1",
            lease_duration=LEASE,
        )

        outcome = worker.process_once(NOW)
        idle = worker.process_once(NOW + timedelta(seconds=1))

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertEqual(RunLaunchTickDisposition.IDLE, idle.disposition)
        self.assertEqual(1, len(database["runs"].documents))
        assert outcome.run_id is not None
        stored = repository.get_run(run_id=outcome.run_id)
        assert stored is not None
        self.assertEqual(2, stored.context.conversation_revision)
        self.assertEqual(RunStatus.VERIFIED, stored.fence.status)


def _default_lock():  # type: ignore[no-untyped-def]
    from intent_platform.application.default_read_only_scenario import (
        default_dependency_lock,
    )

    return default_dependency_lock()


if __name__ == "__main__":
    unittest.main()
