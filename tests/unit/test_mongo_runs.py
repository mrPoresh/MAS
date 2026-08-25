from __future__ import annotations

import copy
import unittest
from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import timedelta
from typing import Any, Self

from intent_platform.application.default_action_policies import (
    DefaultActingScenarioRepository,
    default_action_dependency_lock,
)
from intent_platform.application.reply_delivery import build_reply_plan
from intent_platform.application.run_launch_worker import (
    RunConversation,
    RunLaunchTickDisposition,
    RunLaunchWorker,
)
from intent_platform.application.turn_run_launcher import RunSubject, TurnRunLauncher
from intent_platform.domain.assembly import (
    ActiveRunFence,
    ClarificationEpisodeState,
    ClarificationEpisodeTransition,
    commit_clarification_transition,
)
from intent_platform.domain.base import ArtifactMeta, ArtifactRef, fingerprint_text
from intent_platform.domain.context import RunContext, TurnSnapshot
from intent_platform.domain.delivery import ReplyPlan
from intent_platform.domain.enums import (
    ActionName,
    IntentId,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.execution import ActionCommand
from intent_platform.domain.read_outcomes import (
    CombinedReadOnlyResponse,
    ResponseIntentPart,
)
from intent_platform.observability import TraceContext, new_trace
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.ingress_codec import turn_snapshot_document_payload
from intent_platform.storage.mongo_run_budget import (
    MongoRunBudget,
    RunBudgetContractError,
)
from intent_platform.storage.mongo_runs import (
    MongoSealedTurnRepository,
    RunCommitConflict,
)
from intent_platform.storage.outbox_codec import outbox_entry_from_document
from intent_platform.storage.run_models import (
    MalformedRunStorage,
    SealedTurnLeaseConflict,
    SealedTurnRecord,
)
from pydantic import ValidationError

from tests.unit.test_action_pipeline import (
    _active_run,
    _context,
    _operator_case,
    _pipeline,
    _understanding,
)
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
        self.fail_insert = False
        self.fail_update = False
        self.miss_update = False

    def find_one(
        self,
        query: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> dict[str, Any] | None:
        return next((item for item in self.documents if _matches(item, query)), None)

    def insert_one(
        self,
        document: Mapping[str, Any],
        *,
        session: object | None = None,
    ) -> object:
        if self.fail_insert:
            raise RuntimeError(f"injected {self.name} insert failure")
        candidate = copy.deepcopy(dict(document))
        for fields in self.unique:
            key = tuple(_field(candidate, field) for field in fields)
            if any(
                tuple(_field(item, field) for field in fields) == key for item in self.documents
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
        session: object | None = None,
    ) -> dict[str, Any] | None:
        if self.fail_update:
            raise RuntimeError(f"injected {self.name} update failure")
        if self.miss_update:
            return None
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
            "action_commands": _Collection(
                "action_commands",
                (
                    ("tenant_id", "command_id"),
                    ("tenant_id", "idempotency_key"),
                ),
            ),
            "messages": _Collection(
                "messages",
                (("tenant_id", "message_id"),),
            ),
            "run_budgets": _Collection(
                "run_budgets",
                (("tenant_id", "run_id"),),
            ),
            "conversations": _Collection(
                "conversations",
                (("tenant_id", "conversation_id"),),
            ),
        }

    def __getitem__(self, name: str) -> _Collection:
        return self.collections[name]

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        return {
            name: copy.deepcopy(collection.documents)
            for name, collection in self.collections.items()
        }

    def restore(self, snapshot: Mapping[str, list[dict[str, Any]]]) -> None:
        for name, documents in snapshot.items():
            self.collections[name].documents = copy.deepcopy(documents)


class _Transaction(AbstractContextManager[object]):
    def __init__(self, database: _Database) -> None:
        self._database = database
        self._before: dict[str, list[dict[str, Any]]] | None = None

    def __enter__(self) -> object:
        self._before = self._database.snapshot()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_value: object,
        traceback: object,
    ) -> None:
        if exc_type is not None and self._before is not None:
            self._database.restore(self._before)


class _Session(AbstractContextManager["_Session"]):
    def __init__(self, database: _Database) -> None:
        self._database = database

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_value: object,
        traceback: object,
    ) -> None:
        return None

    def start_transaction(self) -> _Transaction:
        return _Transaction(self._database)


class _Client:
    def __init__(self, database: _Database) -> None:
        self._database = database

    def start_session(self) -> _Session:
        return _Session(self._database)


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


def _seed(
    database: _Database,
    snapshot: TurnSnapshot | None = None,
    *,
    trace_context: TraceContext | None = None,
) -> TurnSnapshot:
    sealed = snapshot if snapshot is not None else _snapshot()
    document = turn_snapshot_document_payload(sealed)
    if trace_context is not None:
        document["trace_context"] = trace_context.model_dump(mode="python")
    document["_id"] = {"tenant_id": sealed.tenant_id, "turn_id": sealed.turn_id}
    database["turn_snapshots"].insert_one(document)
    database["conversations"].insert_one(
        {
            "tenant_id": sealed.tenant_id,
            "conversation_id": sealed.conversation_id,
            "user_id": "user-1",
            "preferred_language": "ru",
            "revision": sealed.conversation_revision,
            "last_message_sequence": sealed.high_watermark,
            "delivery_proof_epoch": 0,
            "clarification_episode": ClarificationEpisodeState().model_dump(mode="python"),
            "requires_operator": False,
            "operator_required_at": None,
            "created_at": NOW - timedelta(minutes=1),
            "updated_at": NOW - timedelta(seconds=1),
            "closed_at": None,
        }
    )
    return sealed


def _repository(database: _Database, *, tenant_id: str = TENANT) -> MongoSealedTurnRepository:
    return MongoSealedTurnRepository(  # type: ignore[arg-type]
        database,
        _Client(database),
        tenant_id=tenant_id,
    )


def _prepared() -> tuple[RunContext, ActiveRunFence]:
    snapshot = _snapshot()
    context = _context().model_copy(
        update={
            "conversation_revision": snapshot.conversation_revision,
            "turn_fingerprint": snapshot.canonical_fingerprint(),
        }
    )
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


def _prepared_action() -> tuple[
    TurnSnapshot,
    RunContext,
    ActiveRunFence,
    ActionCommand,
    ReplyPlan,
]:
    snapshot = _snapshot(sequences=(1, 2, 3, 4))
    context = _context().model_copy(
        update={
            "conversation_revision": snapshot.conversation_revision,
            "turn_fingerprint": snapshot.canonical_fingerprint(),
        }
    )
    verification, evidence = _operator_case()
    outcome = _pipeline().run(
        context,
        verification,
        evidence,
        understanding=_understanding(IntentId.HUMAN_OPERATOR, context=context),
        active_run=_active_run(),
        now=NOW,
    )
    assert outcome.command is not None
    return (
        snapshot,
        context,
        outcome.run_fence,
        outcome.command,
        build_reply_plan(
            context,
            _business_response(context, action=outcome.command.action),
            outcome.command.action,
            NOW,
        ),
    )


def _business_response(
    context: RunContext,
    *,
    action: ActionName,
) -> CombinedReadOnlyResponse:
    intent_id = (
        IntentId.BONUS_REQUEST if action == ActionName.REQUEST_BONUS else IntentId.HUMAN_OPERATOR
    )
    part_meta = ArtifactMeta(
        artifact_id="response-part-1",
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        created_at=NOW,
    )
    part = ResponseIntentPart(
        meta=part_meta,
        intent_id=intent_id,
        decision=VerificationDecision.APPROVED,
        reason_codes=("authoritative_read_complete",),
        text="Pre-action response.",
    )
    verification_ref = ArtifactRef(
        artifact_id="verification-1",
        artifact_kind="verification_result",
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        fingerprint=fingerprint_text("verification-1"),
    )
    return CombinedReadOnlyResponse(
        meta=ArtifactMeta(
            artifact_id="combined-response-1",
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=NOW,
        ),
        verification_ref=verification_ref,
        language="ru",
        intent_parts=(part,),
        aggregate_decision=VerificationDecision.APPROVED,
        partial=False,
        clarification_required=False,
        handoff_required=action == ActionName.MARK_OPERATOR_REQUIRED,
        text=part.text,
    )


def _clarification(
    context: RunContext,
    *,
    current: ClarificationEpisodeState | None = None,
) -> ClarificationEpisodeTransition:
    _, transition = commit_clarification_transition(
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        turn_id=context.turn_id,
        counted_revision=context.conversation_revision,
        current=current if current is not None else ClarificationEpisodeState(),
        started_at=NOW,
    )
    return transition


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
    def _claimed(
        self,
        database: _Database,
        snapshot: TurnSnapshot | None = None,
    ) -> MongoSealedTurnRepository:
        _seed(database, snapshot)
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
        self.assertIsNone(stored.command)
        self.assertIsNone(stored.reply_plan)

    def test_malformed_trace_sidecar_does_not_quarantine_a_run(self) -> None:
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
        database["runs"].documents[0]["trace_context"] = {"trace_id": "private-malformed-value"}

        stored = repository.get_run(run_id=context.run_id)

        assert stored is not None
        self.assertEqual(context, stored.context)
        self.assertEqual(fence, stored.fence)
        self.assertIsNone(stored.trace_context)

    def test_an_action_run_and_its_business_command_commit_together(self) -> None:
        database = _Database()
        snapshot, context, fence, command, reply_plan = _prepared_action()
        repository = self._claimed(database, snapshot)

        repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="commit_fence_intact",
            command=command,
            reply_plan=reply_plan,
            now=NOW,
        )

        self.assertEqual(1, len(database["runs"].documents))
        self.assertEqual(1, len(database["action_commands"].documents))
        entry = outbox_entry_from_document(database["action_commands"].documents[0])
        self.assertEqual(context.run_id, entry.run_id)
        self.assertEqual(command, entry.command)
        self.assertEqual(command.command_id, fence.action_commit.command_id)  # type: ignore[union-attr]
        stored = repository.get_run(run_id=context.run_id)
        assert stored is not None
        self.assertEqual(command, stored.command)
        self.assertEqual(reply_plan, stored.reply_plan)
        self.assertEqual([], database["messages"].documents)

    def test_an_action_run_replays_only_its_exact_business_bundle(self) -> None:
        database = _Database()
        snapshot, context, fence, command, reply_plan = _prepared_action()
        repository = self._claimed(database, snapshot)
        repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="commit_fence_intact",
            command=command,
            reply_plan=reply_plan,
            now=NOW,
        )
        committed = database.snapshot()

        repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-9",
            context=context,
            fence=fence,
            reason_code="commit_fence_intact",
            command=command,
            reply_plan=reply_plan,
            now=NOW + timedelta(seconds=1),
        )
        changed = command.model_copy(update={"deadline_at": command.deadline_at - LEASE})
        with self.assertRaises(RunCommitConflict):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-9",
                context=context,
                fence=fence,
                reason_code="commit_fence_intact",
                command=changed,
                reply_plan=reply_plan,
                now=NOW + timedelta(seconds=1),
            )
        changed_response = _business_response(
            context,
            action=command.action,
        )
        changed_response = changed_response.model_copy(
            update={
                "meta": changed_response.meta.model_copy(
                    update={"artifact_id": "combined-response-2"}
                )
            }
        )
        changed_plan = build_reply_plan(
            context,
            changed_response,
            command.action,
            NOW,
        )
        with self.assertRaises(RunCommitConflict):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-9",
                context=context,
                fence=fence,
                reason_code="commit_fence_intact",
                command=command,
                reply_plan=changed_plan,
                now=NOW + timedelta(seconds=1),
            )

        self.assertEqual(committed, database.snapshot())

    def test_a_committed_fence_without_its_command_fails_closed(self) -> None:
        database = _Database()
        snapshot, context, fence, _, _ = _prepared_action()
        repository = self._claimed(database, snapshot)
        before = database.snapshot()

        with self.assertRaises(RepositoryContractError):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="commit_fence_intact",
                now=NOW,
            )

        self.assertEqual(before, database.snapshot())

    def test_a_business_command_and_reply_plan_must_move_together(self) -> None:
        for retained in ("command", "reply_plan"):
            with self.subTest(retained=retained):
                database = _Database()
                snapshot, context, fence, command, reply_plan = _prepared_action()
                repository = self._claimed(database, snapshot)
                before = database.snapshot()

                with self.assertRaises(RepositoryContractError):
                    repository.record_run(
                        turn_id=context.turn_id,
                        worker_id="worker-1",
                        context=context,
                        fence=fence,
                        reason_code="commit_fence_intact",
                        command=command if retained == "command" else None,
                        reply_plan=reply_plan if retained == "reply_plan" else None,
                        now=NOW,
                    )

                self.assertEqual(before, database.snapshot())

    def test_store_reply_cannot_be_a_parent_launch_command(self) -> None:
        database = _Database()
        snapshot, context, fence, command, reply_plan = _prepared_action()
        repository = self._claimed(database, snapshot)
        before = database.snapshot()
        store_reply = command.model_copy(update={"action": ActionName.STORE_REPLY})

        with self.assertRaises(RepositoryContractError):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="commit_fence_intact",
                command=store_reply,
                reply_plan=reply_plan,
                now=NOW,
            )

        self.assertEqual(before, database.snapshot())

    def test_malformed_stored_business_bundle_fails_strict_decoding(self) -> None:
        for field in ("command", "reply_plan"):
            with self.subTest(field=field):
                database = _Database()
                snapshot, context, fence, command, reply_plan = _prepared_action()
                repository = self._claimed(database, snapshot)
                repository.record_run(
                    turn_id=context.turn_id,
                    worker_id="worker-1",
                    context=context,
                    fence=fence,
                    reason_code="commit_fence_intact",
                    command=command,
                    reply_plan=reply_plan,
                    now=NOW,
                )
                if field == "command":
                    database["runs"].documents[0]["command"]["action"] = "unknown"
                else:
                    database["runs"].documents[0]["reply_plan"]["text"] = "tampered"

                with self.assertRaises(MalformedRunStorage):
                    repository.get_run(run_id=context.run_id)

    def test_a_command_that_does_not_match_the_commit_fence_fails_closed(self) -> None:
        database = _Database()
        snapshot, context, fence, command, reply_plan = _prepared_action()
        repository = self._claimed(database, snapshot)
        before = database.snapshot()
        mismatched = command.model_copy(update={"command_id": "command-other"})

        with self.assertRaises(RepositoryContractError):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="commit_fence_intact",
                command=mismatched,
                reply_plan=reply_plan,
                now=NOW,
            )

        self.assertEqual(before, database.snapshot())

    def test_replay_fails_closed_if_the_committed_command_is_missing(self) -> None:
        database = _Database()
        snapshot, context, fence, command, reply_plan = _prepared_action()
        repository = self._claimed(database, snapshot)
        repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="commit_fence_intact",
            command=command,
            reply_plan=reply_plan,
            now=NOW,
        )
        database["action_commands"].documents.clear()
        broken_state = database.snapshot()

        with self.assertRaises(RunCommitConflict):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-9",
                context=context,
                fence=fence,
                reason_code="commit_fence_intact",
                command=command,
                reply_plan=reply_plan,
                now=NOW + timedelta(seconds=1),
            )

        self.assertEqual(broken_state, database.snapshot())

    def test_stamp_failure_rolls_back_the_business_command_with_the_run(self) -> None:
        database = _Database()
        snapshot, context, fence, command, reply_plan = _prepared_action()
        repository = self._claimed(database, snapshot)
        before = database.snapshot()
        database["turn_snapshots"].fail_update = True

        with self.assertRaises(RuntimeError):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="commit_fence_intact",
                command=command,
                reply_plan=reply_plan,
                now=NOW,
            )

        self.assertEqual(before, database.snapshot())
        self.assertEqual([], database["action_commands"].documents)
        self.assertEqual([], database["messages"].documents)

    def test_clarification_run_episode_and_stamp_commit_atomically(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        transition = _clarification(context)

        stamped = repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="clarification_required",
            clarification=transition,
            now=NOW,
        )

        self.assertEqual(context.run_id, stamped.run_id)
        self.assertEqual(1, len(database["runs"].documents))
        self.assertEqual(
            transition.after.model_dump(mode="python"),
            database["conversations"].documents[0]["clarification_episode"],
        )
        self.assertEqual(
            context.conversation_revision,
            database["conversations"].documents[0]["revision"],
        )
        self.assertEqual(NOW, database["conversations"].documents[0]["updated_at"])
        self.assertEqual(
            transition.canonical_fingerprint(),
            database["turn_snapshots"].documents[0]["clarification_transition_fingerprint"],
        )

    def test_exact_clarification_replay_is_idempotent(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        transition = _clarification(context)
        repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="clarification_required",
            clarification=transition,
            now=NOW,
        )
        committed = database.snapshot()

        replayed = repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-9",
            context=context,
            fence=fence,
            reason_code="clarification_required",
            clarification=transition,
            now=NOW + timedelta(seconds=1),
        )

        self.assertEqual(context.run_id, replayed.run_id)
        self.assertEqual(committed, database.snapshot())

    def test_replay_cannot_change_run_or_clarification_payload(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        transition = _clarification(context)
        repository.record_run(
            turn_id=context.turn_id,
            worker_id="worker-1",
            context=context,
            fence=fence,
            reason_code="clarification_required",
            clarification=transition,
            now=NOW,
        )
        committed = database.snapshot()

        with self.assertRaises(RunCommitConflict):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="different_reason",
                clarification=transition,
                now=NOW + timedelta(seconds=1),
            )
        with self.assertRaises(RunCommitConflict):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="clarification_required",
                clarification=None,
                now=NOW + timedelta(seconds=1),
            )

        self.assertEqual(committed, database.snapshot())

    def test_stale_conversation_or_episode_is_a_retryable_conflict(self) -> None:
        for stale in ("revision", "episode"):
            with self.subTest(stale=stale):
                database = _Database()
                repository = self._claimed(database)
                context, fence = _prepared()
                transition = _clarification(context)
                conversation = database["conversations"].documents[0]
                if stale == "revision":
                    conversation["revision"] = context.conversation_revision + 1
                else:
                    _, prior = commit_clarification_transition(
                        tenant_id=context.tenant_id,
                        conversation_id=context.conversation_id,
                        turn_id="turn-prior",
                        counted_revision=context.conversation_revision - 1,
                        current=ClarificationEpisodeState(),
                        started_at=NOW - timedelta(seconds=1),
                    )
                    conversation["clarification_episode"] = prior.after.model_dump(mode="python")
                before = database.snapshot()

                with self.assertRaises(RunCommitConflict):
                    repository.record_run(
                        turn_id=context.turn_id,
                        worker_id="worker-1",
                        context=context,
                        fence=fence,
                        reason_code="clarification_required",
                        clarification=transition,
                        now=NOW,
                    )

                self.assertEqual(before, database.snapshot())

    def test_snapshot_revision_must_match_the_pinned_context(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        database["turn_snapshots"].documents[0]["conversation_revision"] = (
            context.conversation_revision + 1
        )
        before = database.snapshot()

        with self.assertRaises(RepositoryContractError):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="read_only_run_completed",
                now=NOW,
            )

        self.assertEqual(before, database.snapshot())

    def test_clarification_cas_race_rolls_back_without_partial_run(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        transition = _clarification(context)
        before = database.snapshot()
        database["conversations"].miss_update = True

        with self.assertRaises(RunCommitConflict):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="clarification_required",
                clarification=transition,
                now=NOW,
            )

        self.assertEqual(before, database.snapshot())

    def test_run_insert_failure_rolls_back_episode_and_stamp(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        transition = _clarification(context)
        before = database.snapshot()
        database["runs"].fail_insert = True

        with self.assertRaises(RuntimeError):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="clarification_required",
                clarification=transition,
                now=NOW,
            )

        self.assertEqual(before, database.snapshot())

    def test_stamp_failure_rolls_back_run_and_episode(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        transition = _clarification(context)
        before = database.snapshot()
        database["turn_snapshots"].fail_update = True

        with self.assertRaises(RuntimeError):
            repository.record_run(
                turn_id=context.turn_id,
                worker_id="worker-1",
                context=context,
                fence=fence,
                reason_code="clarification_required",
                clarification=transition,
                now=NOW,
            )

        self.assertEqual(before, database.snapshot())

    def test_a_ledger_is_refused_the_collection_that_holds_run_records(self) -> None:
        # The ledger is opened before the run starts; the record is written at
        # the end. Sharing a collection lets the ledger take the unique
        # (tenant_id, turn_id) slot the record needs, so writing the record
        # raises a duplicate key that record_run reads as a redelivery and
        # discards - the run disappears while its turn claims to have one.
        database = _Database()

        with self.assertRaises(RunBudgetContractError):
            MongoRunBudget(database["runs"], tenant_id=TENANT)  # type: ignore[arg-type]

    def test_a_run_record_survives_the_ledger_of_its_own_run(self) -> None:
        database = _Database()
        repository = self._claimed(database)
        context, fence = _prepared()
        MongoRunBudget(
            database["run_budgets"],  # type: ignore[arg-type]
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

        stored = repository.get_run(run_id=context.run_id)
        assert stored is not None
        self.assertEqual("read_only_run_completed", stored.reason_code)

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
        trace = new_trace(trace_id="9" * 32)
        _seed(database, trace_context=trace)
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
                    clarification_episode=ClarificationEpisodeState(),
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
            clock=lambda: NOW,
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
        assert stored.trace_context is not None
        self.assertEqual(trace.trace_id, stored.trace_context.trace_id)
        self.assertEqual(trace.span_id, stored.trace_context.parent_span_id)
        self.assertNotIn("trace_context", stored.model_dump(mode="python"))
        self.assertEqual(
            stored.canonical_fingerprint(),
            stored.model_copy(
                update={"trace_context": stored.trace_context.child()}
            ).canonical_fingerprint(),
        )

    def test_worker_atomically_records_direct_verified_store_reply_and_outbox_command(self) -> None:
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
                    clarification_episode=ClarificationEpisodeState(),
                )

        worker = RunLaunchWorker(
            repository,
            launcher=TurnRunLauncher(
                runtimes=_RuntimeFactory(DefaultActingScenarioRepository()),
                dependency_lock_factory=lambda *, tenant_id: default_action_dependency_lock(
                    tenant_id=tenant_id
                ),
                revisions=_ScriptedRevisions(2),
            ),
            conversations=_Conversations(),
            budgets=_Budgets(),
            clock=lambda: NOW,
            worker_id="worker-1",
            lease_duration=LEASE,
        )

        outcome = worker.process_once(NOW)

        assert outcome.run_id is not None
        stored = repository.get_run(run_id=outcome.run_id)
        assert stored is not None
        self.assertEqual(RunStatus.COMMAND_READY, stored.fence.status)
        self.assertIsNotNone(stored.verified_delivery)
        self.assertIsNone(stored.prepared_delivery)
        assert stored.command is not None and stored.verified_delivery is not None
        self.assertEqual(ActionName.STORE_REPLY, stored.command.action)
        self.assertEqual(stored.command, stored.verified_delivery.command)
        self.assertEqual(1, len(database["action_commands"].documents))
        outbox = outbox_entry_from_document(database["action_commands"].documents[0])
        self.assertEqual(stored.command, outbox.command)


def _default_lock(*, tenant_id):  # type: ignore[no-untyped-def]
    del tenant_id
    from intent_platform.application.default_read_only_scenario import (
        default_dependency_lock,
    )

    return default_dependency_lock()


if __name__ == "__main__":
    unittest.main()
