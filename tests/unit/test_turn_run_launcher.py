from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime, timedelta
from typing import cast

from intent_platform.application.default_read_only_scenario import (
    DEFAULT_POLICY_REF,
    DEFAULT_VERIFIER_REF,
    HISTORY_TOOL_REF,
    DefaultScenarioRepository,
    default_dependency_lock,
    default_tool_definitions,
)
from intent_platform.application.evidence_tool_handlers import (
    EvidenceReaderPort,
    EvidenceReadToolHandler,
    EvidenceToolOperation,
)
from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    InMemoryModelCallReservations,
    ModelUsageMetadata,
    StructuredModelResponse,
)
from intent_platform.application.read_executor import (
    ReadExecutor,
    ReadReservation,
    ReadToolRegistry,
    RegisteredReadTool,
)
from intent_platform.application.read_only_runtime import ReadOnlyIntentRuntime
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import ReadPlanner, ScenarioResolver
from intent_platform.application.turn_run_launcher import (
    RunLaunchDisposition,
    RunLaunchError,
    RunSubject,
    TurnRunLauncher,
    bind_prepared_model_input,
)
from intent_platform.application.understanding_runtime import UnderstandingRuntime
from intent_platform.domain.assembly import (
    append_message,
    close_candidate_manually,
    snapshot_candidate,
    start_candidate,
)
from intent_platform.domain.context import MessageRecord, RunContext, TurnSnapshot
from intent_platform.domain.enums import IntentId, MessageAssemblyDisposition, RunStatus
from intent_platform.domain.read_outcomes import EvidenceReadOutcome
from intent_platform.domain.run import RunUsage
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    MessageDirection,
)
from intent_platform.storage.evidence_readers import ScopedEvidenceReader
from intent_platform.storage.identity import UserRecord

from tests.unit.test_evidence_readers import FakeBusinessReadPort, FakeIdentityRepository

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


class _ReadReservations:
    def reserve_reads(
        self,
        context: RunContext,
        *,
        reservation_key: str,
        read_tool_calls: int,
        parallel_reads_observed: int,
    ) -> ReadReservation:
        return ReadReservation(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            reservation_key=reservation_key,
            read_tool_calls=read_tool_calls,
            parallel_reads_observed=parallel_reads_observed,
            usage=RunUsage(
                read_tool_calls=read_tool_calls,
                max_parallel_reads_observed=parallel_reads_observed,
            ),
        )


class _CurrentHistoryReader:
    """Build authoritative current-conversation Evidence for this launcher test."""

    def read_recent_history(
        self,
        context: RunContext,
        *,
        intent_id: IntentId,
        observed_at: datetime,
    ) -> EvidenceReadOutcome:
        user = UserRecord(
            tenant_id=context.tenant_id,
            user_id=context.subject_id,
            email="user@example.test",
            country="PL",
            revision=context.subject_revision,
            created_at=NOW,
            updated_at=NOW,
        )
        conversation = ConversationRecord(
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            user_id=context.subject_id,
            preferred_language="ru",
            revision=context.conversation_revision,
            last_message_sequence=context.conversation_revision,
            created_at=NOW,
            updated_at=NOW,
        )
        message = BusinessMessageRecord(
            tenant_id=context.tenant_id,
            message_id="message-current-history",
            conversation_id=context.conversation_id,
            user_id=context.subject_id,
            sequence=context.conversation_revision,
            direction=MessageDirection.INBOUND,
            text="нужен оператор",
            language="ru",
            source_event_id="event-current-history",
            created_at=NOW,
        )
        scoped = ScopedEvidenceReader(
            FakeIdentityRepository(user),
            FakeBusinessReadPort(
                tenant_id=context.tenant_id,
                conversations=(conversation,),
                messages=(message,),
            ),
            source_ref=HISTORY_TOOL_REF,
        )
        return scoped.read_recent_history(
            context,
            intent_id=intent_id,
            observed_at=observed_at,
        )


def _handoff_response() -> StructuredModelResponse:
    return StructuredModelResponse(
        output_json=json.dumps(
            {
                "language": "ru",
                "semantic_status": "complete",
                "intents": [
                    {
                        "intent_id": "human_operator",
                        "confidence": 0.99,
                        "explicit_action_requested": False,
                        "entities": [],
                        "missing_fields": [],
                    }
                ],
            }
        ),
        usage=ModelUsageMetadata(
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
            latency_ms=1,
            cost_microunits=0,
        ),
    )


class _RuntimeFactory:
    """Build one real read-only runtime per launch and count the launches."""

    def __init__(self, scenarios: object | None = None) -> None:
        self.created = 0
        self._scenarios = scenarios if scenarios is not None else DefaultScenarioRepository()

    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime:
        self.created += 1
        history_definition = next(
            definition
            for definition in default_tool_definitions(tenant_id)
            if definition.tool_ref == HISTORY_TOOL_REF
        )
        registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition=history_definition,
                    handler=EvidenceReadToolHandler(
                        cast(EvidenceReaderPort, _CurrentHistoryReader()),
                        operation=EvidenceToolOperation.RECENT_HISTORY,
                        language=language,
                        clock=lambda: NOW,
                    ),
                ),
            )
        )
        return ReadOnlyIntentRuntime(
            understanding=UnderstandingRuntime(
                gateway=DeterministicFakeModelGateway((_handoff_response(),)),
                reservations=InMemoryModelCallReservations(),
                clock=lambda: NOW,
            ),
            resolver=ScenarioResolver(self._scenarios),  # type: ignore[arg-type]
            planner=ReadPlanner(registry),
            executor=ReadExecutor(registry, _ReadReservations()),  # type: ignore[arg-type]
            verifier=DeterministicReadOnlyVerifier(
                verifier_ref=DEFAULT_VERIFIER_REF,
                policy_refs=(DEFAULT_POLICY_REF,),
            ),
            clock=lambda: NOW,
        )


class _ScriptedRevisions:
    """Answer each revision probe from a fixed script, so a mid-run move is testable."""

    def __init__(self, *revisions: int) -> None:
        self._revisions = list(revisions)
        self.probes = 0

    def current_conversation_revision(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> int:
        self.probes += 1
        index = min(self.probes - 1, len(self._revisions) - 1)
        return self._revisions[index]


def _snapshot(*, sequences: tuple[int, ...] = (1, 2)) -> TurnSnapshot:
    candidate = None
    for sequence in sequences:
        record = MessageRecord(
            tenant_id="tenant-a",
            message_id=f"message-{sequence}",
            conversation_id="conversation-1",
            source_event_id=f"event-{sequence}",
            sequence=sequence,
            text="нужен оператор",
            received_at=NOW,
        )
        if candidate is None:
            result = start_candidate(record, turn_id="turn-1", observed_at=NOW)
        else:
            result = append_message(candidate, record, observed_at=NOW)
        assert result.disposition == MessageAssemblyDisposition.ACCEPTED
        assert result.candidate is not None
        candidate = result.candidate
    assert candidate is not None
    return snapshot_candidate(close_candidate_manually(candidate, observed_at=NOW))


def _launcher(
    revisions: _ScriptedRevisions,
    *,
    runtimes: _RuntimeFactory | None = None,
) -> TurnRunLauncher:
    return TurnRunLauncher(
        runtimes=runtimes or _RuntimeFactory(),
        dependency_lock_factory=default_dependency_lock,
        revisions=revisions,
    )


def _subject(*, tenant_id: str = "tenant-a", revision: int = 7) -> RunSubject:
    return RunSubject(tenant_id=tenant_id, subject_id="user-1", revision=revision)


class PreparedRunTests(unittest.TestCase):
    def test_run_carries_the_snapshot_revision_not_a_constant(self) -> None:
        snapshot = _snapshot(sequences=(1, 2, 3, 4))
        prepared = _launcher(_ScriptedRevisions(4)).prepare(
            snapshot,
            subject=_subject(),
            observed_at=NOW,
        )

        self.assertEqual(4, snapshot.conversation_revision)
        self.assertEqual(4, prepared.context.conversation_revision)
        self.assertEqual(4, prepared.fence.conversation_revision)
        self.assertEqual(4, prepared.fence.turn_high_watermark)
        self.assertEqual(snapshot.canonical_fingerprint(), prepared.context.turn_fingerprint)
        self.assertEqual(snapshot.turn_id, prepared.context.turn_id)
        self.assertEqual(snapshot.conversation_id, prepared.context.conversation_id)
        self.assertEqual(7, prepared.context.subject_revision)
        self.assertEqual(RunStatus.CREATED, prepared.fence.status)
        self.assertEqual(NOW + timedelta(seconds=60), prepared.context.deadline_at)

    def test_run_pins_the_scenario_of_its_own_dependency_lock(self) -> None:
        prepared = _launcher(_ScriptedRevisions(2)).prepare(
            _snapshot(),
            subject=_subject(),
            observed_at=NOW,
        )

        lock = default_dependency_lock()
        self.assertEqual(lock, prepared.context.dependency_lock)
        self.assertEqual(lock.scenario, prepared.context.scenario_ref)

    def test_same_turn_prepares_a_stable_run_id(self) -> None:
        launcher = _launcher(_ScriptedRevisions(2))
        first = launcher.prepare(_snapshot(), subject=_subject(), observed_at=NOW)
        second = launcher.prepare(_snapshot(), subject=_subject(), observed_at=NOW)

        self.assertEqual(first.context.run_id, second.context.run_id)
        self.assertEqual(first.context.run_id, first.fence.run_id)

    def test_cross_tenant_subject_cannot_launch_a_sealed_turn(self) -> None:
        with self.assertRaises(RunLaunchError):
            _launcher(_ScriptedRevisions(2)).prepare(
                _snapshot(),
                subject=_subject(tenant_id="tenant-b"),
                observed_at=NOW,
            )

    def test_naive_clock_is_rejected(self) -> None:
        with self.assertRaises(RunLaunchError):
            _launcher(_ScriptedRevisions(2)).prepare(
                _snapshot(),
                subject=_subject(),
                observed_at=NOW.replace(tzinfo=None),
            )

    def test_snapshot_behind_its_conversation_cannot_pin_a_fence(self) -> None:
        trailing = _snapshot().model_copy(update={"conversation_revision": 5})

        self.assertEqual(2, trailing.high_watermark)
        with self.assertRaises(RunLaunchError):
            _launcher(_ScriptedRevisions(5)).prepare(
                trailing,
                subject=_subject(),
                observed_at=NOW,
            )

    def test_deadline_must_stay_inside_the_platform_ceiling(self) -> None:
        for deadline in (timedelta(0), timedelta(seconds=-1), timedelta(minutes=6)):
            with self.subTest(deadline=deadline), self.assertRaises(ValueError):
                TurnRunLauncher(
                    runtimes=_RuntimeFactory(),
                    dependency_lock_factory=default_dependency_lock,
                    revisions=_ScriptedRevisions(2),
                    deadline=deadline,
                )


class RunLaunchTests(unittest.TestCase):
    def test_intact_fence_completes_and_replies(self) -> None:
        runtimes = _RuntimeFactory()
        launcher = _launcher(_ScriptedRevisions(2), runtimes=runtimes)
        prepared = launcher.prepare(_snapshot(), subject=_subject(), observed_at=NOW)
        prepared = bind_prepared_model_input(
            prepared,
            model_input="нужен оператор",
            mode="contextual",
        )

        launch = launcher.launch(prepared, model_input="нужен оператор", language="ru")

        self.assertEqual(RunLaunchDisposition.COMPLETED, launch.disposition)
        self.assertEqual("revision_fence_intact", launch.reason_code)
        self.assertIsNotNone(launch.runtime)
        self.assertIsNotNone(launch.reply)
        assert launch.runtime is not None
        assert launch.runtime.status == "completed"
        self.assertEqual(launch.runtime.outcome.response, launch.reply)
        self.assertEqual(1, runtimes.created)

    def test_late_fragment_before_the_run_supersedes_without_calling_the_model(self) -> None:
        runtimes = _RuntimeFactory()
        revisions = _ScriptedRevisions(3)
        launcher = _launcher(revisions, runtimes=runtimes)
        prepared = launcher.prepare(_snapshot(), subject=_subject(), observed_at=NOW)
        prepared = bind_prepared_model_input(
            prepared,
            model_input="нужен оператор",
            mode="contextual",
        )

        launch = launcher.launch(prepared, model_input="нужен оператор", language="ru")

        self.assertEqual(RunLaunchDisposition.SUPERSEDED, launch.disposition)
        self.assertEqual("late_fragment_before_action_commit", launch.reason_code)
        self.assertIsNone(launch.reply)
        self.assertIsNone(launch.runtime)
        self.assertEqual(0, runtimes.created)
        self.assertEqual(1, revisions.probes)

    def test_late_fragment_during_the_run_keeps_the_outcome_but_drops_the_reply(self) -> None:
        runtimes = _RuntimeFactory()
        revisions = _ScriptedRevisions(2, 3)
        launcher = _launcher(revisions, runtimes=runtimes)
        prepared = launcher.prepare(_snapshot(), subject=_subject(), observed_at=NOW)
        prepared = bind_prepared_model_input(
            prepared,
            model_input="нужен оператор",
            mode="contextual",
        )

        launch = launcher.launch(prepared, model_input="нужен оператор", language="ru")

        self.assertEqual(RunLaunchDisposition.SUPERSEDED, launch.disposition)
        self.assertEqual("late_fragment_before_action_commit", launch.reason_code)
        self.assertIsNone(launch.reply)
        self.assertIsNotNone(launch.runtime)
        self.assertEqual(1, runtimes.created)
        self.assertEqual(2, revisions.probes)


if __name__ == "__main__":
    unittest.main()
