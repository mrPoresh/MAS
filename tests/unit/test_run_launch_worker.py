from __future__ import annotations

import json
import unittest
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import cast

from intent_platform.application.action_commit import ActionCommitGate
from intent_platform.application.action_pipeline import (
    ActionPipeline,
    ActionPipelineDisposition,
    ActionPipelineOutcome,
)
from intent_platform.application.action_proposer import ActionProposer
from intent_platform.application.conversation_model_input import (
    ConversationHistoryMessage,
    ConversationMessageRole,
    ConversationModelInput,
    ConversationModelInputError,
    ConversationTurnMessage,
    build_conversation_model_input,
)
from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    DefaultActingScenarioRepository,
    default_action_dependency_lock,
    default_action_policy_catalog,
)
from intent_platform.application.default_read_only_scenario import (
    ACCOUNT_PROFILE_TOOL_REF,
    DEFAULT_POLICY_REF,
    DEFAULT_VERIFIER_REF,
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
from intent_platform.application.policy_engine import (
    DenyByDefaultPolicyEngine,
    StaticEmergencyDeny,
)
from intent_platform.application.read_executor import (
    ReadExecutor,
    ReadToolRegistry,
    RegisteredReadTool,
)
from intent_platform.application.read_only_runtime import (
    ReadOnlyIntentRuntime,
    ReadOnlyRuntimeCompleted,
)
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import ReadPlanner, ScenarioResolver
from intent_platform.application.run_audit import RunAudit, build_run_audit
from intent_platform.application.run_launch_worker import (
    RunConversation,
    RunLaunchRetryableError,
    RunLaunchTickDisposition,
    RunLaunchTickOutcome,
    RunLaunchWorker,
    RunLaunchWorkerContractError,
    _turn_was_understood,
)
from intent_platform.application.turn_run_launcher import (
    ReadOnlyRuntimeFactory,
    RunLaunchError,
    RunSubject,
    TurnRunLauncher,
    bind_prepared_model_input,
)
from intent_platform.application.understanding_runtime import UnderstandingRuntime
from intent_platform.application.verified_reply_delivery import (
    PreparedVerifiedResponseDelivery,
)
from intent_platform.domain.assembly import (
    ActiveRunFence,
    ClarificationEpisodeState,
    ClarificationEpisodeTransition,
    commit_clarification_transition,
)
from intent_platform.domain.context import RunContext, TurnSnapshot
from intent_platform.domain.delivery import ReplyPlan
from intent_platform.domain.enums import (
    ActionName,
    ClarificationTransitionDisposition,
    IntentId,
    RunStatus,
    VerificationDecision,
)
from intent_platform.domain.execution import ActionCommand
from intent_platform.observability import FlowEvent, FlowRecorder, set_flow_recorder
from intent_platform.storage.evidence_readers import ScopedEvidenceReader
from intent_platform.storage.identity import UserRecord
from pydantic import ValidationError

from tests.unit.factories import context as fixture_context
from tests.unit.test_action_pipeline import (
    TENANT,
    _Activation,
    _activation,
    _evidence,
    _verification,
)
from tests.unit.test_evidence_readers import (
    FakeBusinessReadPort,
    FakeIdentityRepository,
)
from tests.unit.test_read_only_runtime import (
    _response as _read_only_response,
)
from tests.unit.test_read_only_runtime import (
    _runtime as _read_only_runtime,
)
from tests.unit.test_turn_run_launcher import (
    NOW,
    _ReadReservations,
    _RuntimeFactory,
    _ScriptedRevisions,
    _snapshot,
)

LEASE = timedelta(seconds=65)
CONVERSATION = "conversation-1"


class _Sealed:
    def __init__(
        self,
        snapshot: TurnSnapshot,
        *,
        attempt_count: int = 1,
        available_at: datetime = NOW,
        lease_owner: str | None = "worker-1",
        lease_until: datetime | None = None,
        dead_lettered_at: datetime | None = None,
    ) -> None:
        self.tenant_id = snapshot.tenant_id
        self.conversation_id = snapshot.conversation_id
        self.turn_id = snapshot.turn_id
        self.snapshot = snapshot
        self.attempt_count = attempt_count
        self.available_at = available_at
        self.dead_lettered_at = dead_lettered_at
        self.lease_owner = lease_owner
        self.lease_until = lease_until if lease_until is not None else NOW + LEASE


class _Repository:
    def __init__(
        self,
        sealed: _Sealed | None,
        *,
        record_error: RunLaunchRetryableError | None = None,
    ) -> None:
        self.tenant_id = TENANT
        self._sealed = sealed
        self._record_error = record_error
        self.runs: list[tuple[RunContext, ActiveRunFence, str]] = []
        self.commands: list[ActionCommand | None] = []
        self.reply_plans: list[ReplyPlan | None] = []
        self.verified_deliveries: list[PreparedVerifiedResponseDelivery | None] = []
        self.record_times: list[datetime] = []
        self.audits: list[RunAudit | None] = []
        self.clarifications: list[ClarificationEpisodeTransition | None] = []
        self.releases: list[str] = []
        self.dead_letters: list[str] = []

    def claim_sealed_turn(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> _Sealed | None:
        if self._sealed is None:
            return None
        claimed = self._sealed
        self._sealed = None
        claimed.lease_owner = str(worker_id)
        claimed.lease_until = lease_until
        return claimed

    def record_run(
        self,
        *,
        turn_id: object,
        worker_id: object,
        context: RunContext,
        fence: ActiveRunFence,
        reason_code: str,
        command: ActionCommand | None,
        reply_plan: ReplyPlan | None,
        verified_delivery: PreparedVerifiedResponseDelivery | None = None,
        audit: RunAudit | None = None,
        clarification: ClarificationEpisodeTransition | None,
        now: datetime,
    ) -> _Sealed:
        if self._record_error is not None:
            raise self._record_error
        self.runs.append((context, fence, reason_code))
        self.commands.append(command)
        self.reply_plans.append(reply_plan)
        self.verified_deliveries.append(verified_delivery)
        self.record_times.append(now)
        self.audits.append(audit)
        self.clarifications.append(clarification)
        return _Sealed(context_snapshot(context))

    def release_for_retry(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> _Sealed:
        self.releases.append(reason_code)
        sealed = _Sealed(_snapshot(), available_at=available_at)
        sealed.lease_owner = None
        return sealed

    def dead_letter(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> _Sealed:
        self.dead_letters.append(reason_code)
        sealed = _Sealed(_snapshot(), dead_lettered_at=now)
        sealed.lease_owner = None
        return sealed


def context_snapshot(context: RunContext) -> TurnSnapshot:
    return _snapshot()


class _Conversations:
    def __init__(
        self,
        *,
        revision: int = 7,
        language: str = "ru",
        clarification_episode: ClarificationEpisodeState | None = None,
    ) -> None:
        self._revision = revision
        self._language = language
        self._clarification_episode = clarification_episode or ClarificationEpisodeState()
        self.calls: list[str] = []

    def conversation_for(self, *, tenant_id: str, conversation_id: str) -> RunConversation:
        self.calls.append(conversation_id)
        return RunConversation(
            subject=RunSubject(
                tenant_id=tenant_id,
                subject_id="user-1",
                revision=self._revision,
            ),
            language=self._language,
            clarification_episode=self._clarification_episode,
        )


class _ModelInputs:
    def __init__(
        self,
        envelope: ConversationModelInput,
        *,
        unavailable: bool = False,
    ) -> None:
        self._envelope = envelope
        self._unavailable = unavailable
        self.calls: list[tuple[str, str, str]] = []

    def model_input_for(
        self,
        *,
        snapshot: TurnSnapshot,
        subject_id: str,
        expected_response_language: str,
    ) -> ConversationModelInput:
        self.calls.append(
            (snapshot.conversation_id, subject_id, expected_response_language)
        )
        if self._unavailable:
            raise ConversationModelInputError("context is unavailable")
        return self._envelope


class _LanguageRecordingFactory(_RuntimeFactory):
    """Record the language the worker holds each run to."""

    def __init__(self) -> None:
        super().__init__(DefaultActingScenarioRepository())
        self.languages: list[str] = []

    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime:
        self.languages.append(language)
        return super().create(tenant_id=tenant_id, language=language)


class _ScriptedClock:
    """Expose every worker clock read and fail if it reads beyond the script."""

    def __init__(self, *values: datetime) -> None:
        self._values = values
        self.calls: list[datetime] = []

    def __call__(self) -> datetime:
        try:
            value = self._values[len(self.calls)]
        except IndexError as exc:
            raise AssertionError("worker read its decision clock too many times") from exc
        self.calls.append(value)
        return value


def _action_response(intent_id: IntentId) -> StructuredModelResponse:
    return StructuredModelResponse(
        output_json=json.dumps(
            {
                "language": "ru",
                "semantic_status": "complete",
                "intents": [
                    {
                        "intent_id": intent_id.value,
                        "confidence": 0.99,
                        "explicit_action_requested": True,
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


class _BonusRuntimeFactory:
    """Build a real bonus read so its Evidence carries the post-tick clock."""

    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime:
        user = UserRecord(
            tenant_id=tenant_id,
            user_id="user-1",
            email="user@example.test",
            country="PL",
            roles=("player",),
            revision=7,
            created_at=NOW,
            updated_at=NOW,
        )
        reader = ScopedEvidenceReader(
            FakeIdentityRepository(user),
            FakeBusinessReadPort(tenant_id=tenant_id),
            source_ref=ACCOUNT_PROFILE_TOOL_REF,
        )
        definition = next(
            item
            for item in default_tool_definitions(tenant_id)
            if item.tool_ref == ACCOUNT_PROFILE_TOOL_REF
        )
        registry = ReadToolRegistry(
            (
                RegisteredReadTool(
                    definition=definition,
                    handler=EvidenceReadToolHandler(
                        cast(EvidenceReaderPort, reader),
                        operation=EvidenceToolOperation.ACCOUNT_PROFILE,
                        language=language,
                        clock=lambda: NOW,
                    ),
                ),
            )
        )
        return ReadOnlyIntentRuntime(
            understanding=UnderstandingRuntime(
                gateway=DeterministicFakeModelGateway(
                    (_action_response(IntentId.BONUS_REQUEST),)
                ),
                reservations=InMemoryModelCallReservations(),
                clock=lambda: NOW,
            ),
            resolver=ScenarioResolver(DefaultActingScenarioRepository()),
            planner=ReadPlanner(registry),
            executor=ReadExecutor(registry, _ReadReservations()),
            verifier=DeterministicReadOnlyVerifier(
                verifier_ref=DEFAULT_VERIFIER_REF,
                policy_refs=(DEFAULT_POLICY_REF,),
            ),
            clock=lambda: NOW,
        )


def _launcher(
    revisions: _ScriptedRevisions,
    *,
    runtimes: ReadOnlyRuntimeFactory | None = None,
) -> TurnRunLauncher:
    return TurnRunLauncher(
        runtimes=runtimes or _RuntimeFactory(DefaultActingScenarioRepository()),
        dependency_lock_factory=default_action_dependency_lock,
        revisions=revisions,
    )


def _pipeline(*, conversation_revision: int = 2) -> ActionPipeline:
    return ActionPipeline(
        proposer=ActionProposer(catalog=default_action_policy_catalog(TENANT)),
        engine=DenyByDefaultPolicyEngine(
            deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
            catalog=default_action_policy_catalog(TENANT),
            emergency=StaticEmergencyDeny(),
        ),
        gate=ActionCommitGate(
            activation=_Activation(
                _activation(conversation_revision=conversation_revision)
            )
        ),
    )


class _StaticRuntimeFactory:
    def __init__(self, *, failed_closed: bool = False) -> None:
        response = _read_only_response(human=False)
        self._response = (
            response.model_copy(update={"output_json": "{}"})
            if failed_closed
            else response
        )

    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime:
        return _read_only_runtime(self._response)


def _episode_after(attempts: int) -> ClarificationEpisodeState:
    current = ClarificationEpisodeState()
    for revision in range(1, attempts + 1):
        _, transition = commit_clarification_transition(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            turn_id=f"turn-{revision}",
            counted_revision=revision,
            current=current,
            started_at=NOW,
        )
        current = transition.after
    return current


def _worker(
    repository: _Repository,
    *,
    revisions: _ScriptedRevisions | None = None,
    pipeline: ActionPipeline | None = None,
    conversations: _Conversations | None = None,
    runtimes: ReadOnlyRuntimeFactory | None = None,
    worker_id: str = "worker-1",
    clock: Callable[[], datetime] = lambda: NOW,
    lease_duration: timedelta = LEASE,
) -> RunLaunchWorker:
    return RunLaunchWorker(
        repository,
        launcher=_launcher(
            revisions if revisions is not None else _ScriptedRevisions(2),
            runtimes=runtimes,
        ),
        conversations=conversations or _Conversations(),
        budgets=_Budgets(),
        pipeline=pipeline,
        worker_id=worker_id,
        clock=clock,
        lease_duration=lease_duration,
    )


class _Budgets:
    """Record every run whose model-call ledger was opened."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.opened: list[str] = []
        self._error = error

    def initialize_run(self, context: RunContext, created_at: datetime) -> None:
        if self._error is not None:
            raise self._error
        self.opened.append(context.run_id)


class _ForeignConversations:
    """A subject from another tenant makes the launcher refuse the sealed turn."""

    def conversation_for(self, *, tenant_id: str, conversation_id: str) -> RunConversation:
        return RunConversation(
            subject=RunSubject(tenant_id="tenant-b", subject_id="user-1", revision=7),
            language="ru",
            clarification_episode=ClarificationEpisodeState(),
        )


def _failing_worker(
    repository: _Repository,
    *,
    pipeline: ActionPipeline | None = None,
    clock: Callable[[], datetime] = lambda: NOW,
    **kwargs: object,
) -> RunLaunchWorker:
    return RunLaunchWorker(
        repository,
        launcher=_launcher(_ScriptedRevisions(2)),
        conversations=_ForeignConversations(),
        budgets=_Budgets(),
        pipeline=pipeline,
        worker_id="worker-1",
        clock=clock,
        lease_duration=LEASE,
        **kwargs,  # type: ignore[arg-type]
    )


class RunLaunchWorkerTests(unittest.TestCase):
    def test_legacy_mode_keeps_plaintext_and_does_not_load_context(self) -> None:
        snapshot = _snapshot()
        envelope = build_conversation_model_input(
            expected_response_language="ru",
            history=(),
            current_user_turn=(
                ConversationTurnMessage(message_id="message-1", text="current"),
            ),
        )
        source = _ModelInputs(envelope)
        worker = RunLaunchWorker(
            _Repository(None),
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=_Conversations(),
            model_inputs=source,
            model_input_mode="legacy",
            budgets=_Budgets(),
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )

        selected = worker._model_input_for(  # noqa: SLF001 - rollback contract
            _Sealed(snapshot),
            _Conversations().conversation_for(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
            ),
        )

        self.assertEqual(snapshot.text, selected)
        self.assertEqual([], source.calls)

    def test_context_selection_emits_bounded_latency_and_sequence_telemetry(self) -> None:
        snapshot = _snapshot(sequences=(7, 8))
        envelope = build_conversation_model_input(
            expected_response_language="ru",
            history=(
                ConversationHistoryMessage(
                    role=ConversationMessageRole.USER,
                    text="previous",
                ),
            ),
            current_user_turn=tuple(
                ConversationTurnMessage(message_id=message_id, text=text)
                for message_id, text in zip(
                    snapshot.message_ids,
                    snapshot.text.split("\n"),
                    strict=True,
                )
            ),
        )
        captured: list[FlowEvent] = []

        class _Capture:
            def export(self, event: FlowEvent) -> None:
                captured.append(event)

        recorder = FlowRecorder(
            service="worker",
            environment="test",
            exporter=_Capture(),
        )
        set_flow_recorder(recorder)
        self.addCleanup(set_flow_recorder, None)
        self.addCleanup(recorder.close)
        worker = RunLaunchWorker(
            _Repository(None),
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=_Conversations(),
            model_inputs=_ModelInputs(envelope),
            model_input_mode="contextual",
            budgets=_Budgets(),
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )

        worker._model_input_for(  # noqa: SLF001 - observability contract
            _Sealed(snapshot),
            _Conversations().conversation_for(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
            ),
        )

        context_finished = next(
            event for event in captured if event.event == "model.input.context.finished"
        )
        selected = next(
            event for event in captured if event.event == "model.input.selected"
        )
        self.assertIsNotNone(context_finished.duration_ms)
        self.assertEqual("contextual", context_finished.model_input_mode)
        self.assertEqual(7, selected.current_turn_sequence_from)
        self.assertEqual(8, selected.current_turn_sequence_to)
        self.assertEqual(1, selected.history_message_count)
        self.assertNotIn("model_input_fingerprint", selected.model_dump(mode="json"))

    def test_contextual_mode_selects_the_canonical_conversation_envelope(self) -> None:
        snapshot = _snapshot()
        envelope = build_conversation_model_input(
            expected_response_language="ru",
            history=(
                ConversationHistoryMessage(
                    role=ConversationMessageRole.ASSISTANT,
                    text="Предыдущий подтверждённый ответ.",
                ),
            ),
            current_user_turn=tuple(
                ConversationTurnMessage(message_id=message_id, text=text)
                for message_id, text in zip(
                    snapshot.message_ids,
                    snapshot.text.split("\n"),
                    strict=True,
                )
            ),
        )
        source = _ModelInputs(envelope)
        worker = RunLaunchWorker(
            _Repository(None),
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=_Conversations(),
            model_inputs=source,
            model_input_mode="contextual",
            budgets=_Budgets(),
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )

        selected = worker._model_input_for(  # noqa: SLF001 - rollout contract
            _Sealed(snapshot),
            _Conversations().conversation_for(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
            ),
        )

        self.assertEqual(envelope.canonical_json(), selected)
        self.assertEqual([(CONVERSATION, "user-1", "ru")], source.calls)

    def test_shadow_mode_builds_context_but_keeps_the_legacy_input(self) -> None:
        snapshot = _snapshot()
        envelope = build_conversation_model_input(
            expected_response_language="ru",
            history=(),
            current_user_turn=(
                ConversationTurnMessage(message_id="message-1", text="current"),
            ),
        )
        source = _ModelInputs(envelope)
        worker = RunLaunchWorker(
            _Repository(None),
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=_Conversations(),
            model_inputs=source,
            model_input_mode="shadow",
            budgets=_Budgets(),
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )

        selected = worker._model_input_for(  # noqa: SLF001 - rollout contract
            _Sealed(snapshot),
            _Conversations().conversation_for(
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
            ),
        )

        self.assertEqual(snapshot.text, selected)
        self.assertEqual(1, len(source.calls))

    def test_context_failure_falls_back_only_in_shadow_mode(self) -> None:
        snapshot = _snapshot()
        envelope = build_conversation_model_input(
            expected_response_language="ru",
            history=(),
            current_user_turn=(
                ConversationTurnMessage(message_id="message-1", text="current"),
            ),
        )
        conversation = _Conversations().conversation_for(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
        )

        shadow = RunLaunchWorker(
            _Repository(None),
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=_Conversations(),
            model_inputs=_ModelInputs(envelope, unavailable=True),
            model_input_mode="shadow",
            budgets=_Budgets(),
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )
        contextual = RunLaunchWorker(
            _Repository(None),
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=_Conversations(),
            model_inputs=_ModelInputs(envelope, unavailable=True),
            model_input_mode="contextual",
            budgets=_Budgets(),
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )

        self.assertEqual(
            snapshot.text,
            shadow._model_input_for(_Sealed(snapshot), conversation),  # noqa: SLF001
        )
        with self.assertRaisesRegex(RunLaunchError, "model input is unavailable"):
            contextual._model_input_for(  # noqa: SLF001 - fail-closed contract
                _Sealed(snapshot),
                conversation,
            )

    def test_contextual_mode_requires_an_explicit_source(self) -> None:
        with self.assertRaisesRegex(ValueError, "require a model input source"):
            RunLaunchWorker(
                _Repository(None),
                launcher=_launcher(_ScriptedRevisions(2)),
                conversations=_Conversations(),
                model_input_mode="contextual",
                budgets=_Budgets(),
                worker_id="worker-1",
                clock=lambda: NOW,
                lease_duration=LEASE,
            )

    def test_an_empty_queue_is_idle(self) -> None:
        outcome = _worker(_Repository(None)).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.IDLE, outcome.disposition)
        self.assertIsNone(outcome.turn_id)

    def test_a_sealed_turn_becomes_a_recorded_run(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))

        outcome = _worker(repository).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertEqual("turn-1", outcome.turn_id)
        self.assertEqual(CONVERSATION, outcome.conversation_id)
        self.assertIsNotNone(outcome.run_id)
        self.assertEqual(1, len(repository.runs))

    def test_the_recorded_run_carries_the_sealed_revision(self) -> None:
        repository = _Repository(_Sealed(_snapshot(sequences=(1, 2, 3))))

        _worker(repository, revisions=_ScriptedRevisions(3)).process_once(NOW)

        context, fence, _ = repository.runs[0]
        self.assertEqual(3, context.conversation_revision)
        self.assertEqual(7, context.subject_revision)
        self.assertEqual(3, fence.turn_high_watermark)

    def test_a_read_only_run_prepares_verified_store_reply_without_a_business_pipeline(
        self,
    ) -> None:
        repository = _Repository(_Sealed(_snapshot()))

        outcome = _worker(repository).process_once(NOW)

        _, fence, reason = repository.runs[0]
        self.assertEqual(RunStatus.COMMAND_READY, fence.status)
        self.assertEqual("read_only_run_completed", reason)
        self.assertIsNone(outcome.action)
        command = repository.commands[0]
        self.assertIsNotNone(command)
        assert command is not None
        self.assertEqual(ActionName.STORE_REPLY, command.action)
        self.assertIsNotNone(repository.reply_plans[0])
        self.assertIsNotNone(repository.verified_deliveries[0])

    def test_a_superseded_turn_never_reaches_the_action_path(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))

        outcome = _worker(
            repository,
            revisions=_ScriptedRevisions(9),
            pipeline=_pipeline(),
        ).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_SUPERSEDED, outcome.disposition)
        self.assertEqual("late_fragment_before_action_commit", outcome.reason_code)
        self.assertIsNone(outcome.action)
        self.assertEqual([None], repository.commands)
        self.assertEqual([None], repository.reply_plans)
        _, fence, _ = repository.runs[0]
        self.assertEqual(RunStatus.CREATED, fence.status)

    def test_unresolved_turns_commit_two_clarifications_then_one_handoff(self) -> None:
        expectations = (
            (
                0,
                RunStatus.COMMAND_READY,
                ClarificationTransitionDisposition.CLARIFICATION_COMMITTED,
                "clarification_required",
            ),
            (
                1,
                RunStatus.COMMAND_READY,
                ClarificationTransitionDisposition.CLARIFICATION_COMMITTED,
                "clarification_required",
            ),
            (
                2,
                RunStatus.HANDOFF,
                ClarificationTransitionDisposition.HANDOFF_COMMITTED,
                "clarification_attempts_exhausted",
            ),
        )
        for prior_attempts, expected_status, expected_disposition, expected_reason in expectations:
            with self.subTest(prior_attempts=prior_attempts):
                revision = prior_attempts + 1
                snapshot = _snapshot(sequences=tuple(range(1, revision + 1)))
                repository = _Repository(_Sealed(snapshot))
                episode = _episode_after(prior_attempts)

                outcome = _worker(
                    repository,
                    revisions=_ScriptedRevisions(revision),
                    conversations=_Conversations(clarification_episode=episode),
                    runtimes=_StaticRuntimeFactory(),
                ).process_once(NOW)

                self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
                self.assertEqual(expected_reason, outcome.reason_code)
                _, fence, recorded_reason = repository.runs[0]
                self.assertEqual(expected_status, fence.status)
                self.assertEqual(expected_reason, recorded_reason)
                transition = repository.clarifications[0]
                assert transition is not None
                self.assertEqual(expected_disposition, transition.disposition)
                self.assertEqual(prior_attempts, transition.before.consecutive_unresolved_turns)
                self.assertEqual(
                    prior_attempts + 1,
                    transition.after.consecutive_unresolved_turns,
                )
                self.assertEqual(revision, transition.counted_revision)
                if expected_status == RunStatus.COMMAND_READY:
                    command = repository.commands[0]
                    delivery = repository.verified_deliveries[0]
                    assert command is not None and delivery is not None
                    self.assertEqual(ActionName.STORE_REPLY, command.action)
                    self.assertEqual(
                        "Пожалуйста, уточните, с чем вам нужна помощь.",
                        command.arguments.text,
                    )
                    self.assertEqual(command, delivery.command)

    def test_a_fourth_unresolved_turn_preserves_the_committed_handoff(self) -> None:
        episode = _episode_after(3)
        repository = _Repository(_Sealed(_snapshot(sequences=(1, 2, 3, 4))))

        outcome = _worker(
            repository,
            revisions=_ScriptedRevisions(4),
            conversations=_Conversations(clarification_episode=episode),
            runtimes=_StaticRuntimeFactory(),
        ).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertEqual(
            "clarification_handoff_already_committed",
            outcome.reason_code,
        )
        _, fence, recorded_reason = repository.runs[0]
        self.assertEqual(RunStatus.HANDOFF, fence.status)
        self.assertEqual(outcome.reason_code, recorded_reason)
        self.assertEqual([None], repository.clarifications)

    def test_the_third_unresolved_turn_atomically_prepares_operator_handoff(self) -> None:
        episode = _episode_after(2)
        snapshot = _snapshot(sequences=(1, 2, 3))
        repository = _Repository(_Sealed(snapshot))

        outcome = _worker(
            repository,
            revisions=_ScriptedRevisions(3),
            conversations=_Conversations(clarification_episode=episode),
            runtimes=_StaticRuntimeFactory(),
            pipeline=_pipeline(conversation_revision=3),
        ).process_once(NOW)

        self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.action)
        self.assertEqual("clarification_attempts_exhausted", outcome.reason_code)
        _, fence, _ = repository.runs[0]
        command = repository.commands[0]
        plan = repository.reply_plans[0]
        transition = repository.clarifications[0]
        assert command is not None and plan is not None and transition is not None
        self.assertEqual(RunStatus.COMMAND_READY, fence.status)
        self.assertEqual(ActionName.MARK_OPERATOR_REQUIRED, command.action)
        self.assertEqual(command.command_id, fence.action_commit.command_id)  # type: ignore[union-attr]
        self.assertEqual(
            ClarificationTransitionDisposition.HANDOFF_COMMITTED,
            transition.disposition,
        )
        self.assertEqual("Ваш запрос на связь с оператором зарегистрирован.", plan.text)

    def test_a_resolved_turn_resets_the_episode_in_the_run_commit(self) -> None:
        episode = _episode_after(2)
        repository = _Repository(_Sealed(_snapshot(sequences=(1, 2, 3))))

        _worker(
            repository,
            revisions=_ScriptedRevisions(3),
            conversations=_Conversations(clarification_episode=episode),
        ).process_once(NOW)

        transition = repository.clarifications[0]
        assert transition is not None
        self.assertEqual(
            ClarificationTransitionDisposition.RESOLUTION_COMMITTED,
            transition.disposition,
        )
        self.assertEqual(episode, transition.before)
        self.assertEqual(0, transition.after.consecutive_unresolved_turns)
        self.assertEqual(3, transition.after.last_counted_revision)

    def test_a_superseded_turn_moves_the_episode_in_neither_direction(self) -> None:
        """A turn replaced before it could commit resolved nothing and failed nothing."""

        episode = _episode_after(2)
        repository = _Repository(_Sealed(_snapshot(sequences=(1, 2, 3))))

        outcome = _worker(
            repository,
            revisions=_ScriptedRevisions(9),
            conversations=_Conversations(clarification_episode=episode),
        ).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_SUPERSEDED, outcome.disposition)
        self.assertEqual([None], repository.clarifications)

    def test_a_failed_closed_runtime_moves_the_episode_in_neither_direction(self) -> None:
        episode = _episode_after(2)
        repository = _Repository(_Sealed(_snapshot(sequences=(1, 2, 3))))

        outcome = _worker(
            repository,
            revisions=_ScriptedRevisions(3),
            conversations=_Conversations(clarification_episode=episode),
            runtimes=_StaticRuntimeFactory(failed_closed=True),
        ).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertEqual("read_only_runtime_failed_closed", outcome.reason_code)
        self.assertEqual([None], repository.clarifications)

    def test_an_episode_commit_conflict_retries_the_whole_run(self) -> None:
        repository = _Repository(
            _Sealed(_snapshot()),
            record_error=RunLaunchRetryableError("clarification state moved"),
        )

        outcome = _worker(repository).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual("run_write_conflict", outcome.reason_code)
        self.assertEqual([], repository.runs)
        self.assertEqual([], repository.clarifications)

    def test_a_handoff_run_drives_the_action_path(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))

        outcome = _worker(repository, pipeline=_pipeline()).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertIsNotNone(outcome.action)
        _, fence, _ = repository.runs[0]
        command = repository.commands[0]
        reply_plan = repository.reply_plans[0]
        self.assertIsNotNone(command)
        self.assertIsNotNone(reply_plan)
        assert (
            command is not None
            and reply_plan is not None
            and fence.action_commit is not None
        )
        self.assertEqual(command.command_id, fence.action_commit.command_id)
        self.assertEqual(command.meta.run_id, reply_plan.meta.run_id)
        self.assertEqual(CONVERSATION, reply_plan.conversation_id)
        self.assertEqual(
            "combined_read_only_response",
            reply_plan.source_response_ref.artifact_kind,
        )
        self.assertIn(
            fence.status,
            {RunStatus.VERIFIED, RunStatus.PROPOSED, RunStatus.COMMAND_READY},
        )

    def test_a_fresh_post_runtime_clock_enqueues_bonus_and_operator_actions(self) -> None:
        tick_at = NOW - timedelta(seconds=3)
        decision_at = NOW + timedelta(seconds=1)
        cases: tuple[tuple[str, ReadOnlyRuntimeFactory, ActionName], ...] = (
            (
                "bonus",
                _BonusRuntimeFactory(),
                ActionName.REQUEST_BONUS,
            ),
            (
                "operator",
                _RuntimeFactory(DefaultActingScenarioRepository()),
                ActionName.MARK_OPERATOR_REQUIRED,
            ),
        )

        for label, runtimes, expected_action in cases:
            with self.subTest(action=label):
                repository = _Repository(
                    _Sealed(_snapshot(), available_at=tick_at)
                )
                clock = _ScriptedClock(decision_at)

                outcome = _worker(
                    repository,
                    pipeline=_pipeline(),
                    runtimes=runtimes,
                    clock=clock,
                ).process_once(tick_at)

                self.assertEqual(
                    ActionPipelineDisposition.ENQUEUED,
                    outcome.action,
                )
                self.assertEqual([decision_at], clock.calls)
                self.assertEqual([decision_at], repository.record_times)
                _, fence, _ = repository.runs[0]
                command = repository.commands[0]
                plan = repository.reply_plans[0]
                assert command is not None and plan is not None
                assert fence.action_commit is not None
                self.assertEqual(expected_action, command.action)
                self.assertEqual(decision_at, command.meta.created_at)
                self.assertEqual(decision_at, fence.action_commit.committed_at)
                self.assertEqual(decision_at, plan.meta.created_at)

    def test_regressed_or_pre_artifact_decision_clock_fails_closed(self) -> None:
        cases = (
            (
                "invalid",
                NOW,
                NOW.replace(tzinfo=None),
                "action_decision_clock_invalid",
                NOW,
            ),
            (
                "regressed",
                NOW,
                NOW - timedelta(seconds=1),
                "action_decision_clock_regressed",
                NOW,
            ),
            (
                "pre_artifact",
                NOW - timedelta(seconds=3),
                NOW - timedelta(seconds=1),
                "action_decision_clock_precedes_runtime_artifact",
                NOW,
            ),
        )

        for label, tick_at, decision_at, reason, recorded_at in cases:
            with self.subTest(clock=label):
                repository = _Repository(
                    _Sealed(_snapshot(), available_at=tick_at)
                )
                clock = _ScriptedClock(decision_at)

                outcome = _worker(
                    repository,
                    pipeline=_pipeline(),
                    runtimes=_RuntimeFactory(DefaultActingScenarioRepository()),
                    clock=clock,
                ).process_once(tick_at)

                self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
                self.assertEqual(ActionPipelineDisposition.NO_ACTION, outcome.action)
                self.assertEqual(reason, outcome.reason_code)
                self.assertEqual([None], repository.commands)
                self.assertEqual([None], repository.reply_plans)
                self.assertEqual([recorded_at], repository.record_times)
                _, fence, recorded_reason = repository.runs[0]
                self.assertEqual(RunStatus.VERIFIED, fence.status)
                self.assertEqual(reason, recorded_reason)
                audit = repository.audits[0]
                assert audit is not None
                self.assertEqual(reason, audit.reason_code)

    def test_a_decision_at_the_run_deadline_prepares_no_command(self) -> None:
        decision_at = NOW + timedelta(seconds=60)
        repository = _Repository(_Sealed(_snapshot()))

        outcome = _worker(
            repository,
            pipeline=_pipeline(),
            runtimes=_RuntimeFactory(DefaultActingScenarioRepository()),
            clock=_ScriptedClock(decision_at),
        ).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertEqual(ActionPipelineDisposition.NO_ACTION, outcome.action)
        self.assertEqual("run_deadline_expired", outcome.reason_code)
        self.assertEqual([None], repository.commands)
        self.assertEqual([None], repository.reply_plans)
        self.assertEqual([decision_at], repository.record_times)
        _, fence, reason = repository.runs[0]
        self.assertEqual(RunStatus.VERIFIED, fence.status)
        self.assertEqual("run_deadline_expired", reason)

    def test_a_decision_inside_the_commit_margin_never_reaches_the_pipeline(self) -> None:
        class _ForbiddenPipeline:
            def run(self, *args: object, **kwargs: object) -> None:
                del args, kwargs
                raise AssertionError("an expired claim reached the action pipeline")

        lease_duration = timedelta(seconds=20)
        decision_at = NOW + timedelta(seconds=15, microseconds=1)
        repository = _Repository(_Sealed(_snapshot()))

        outcome = _worker(
            repository,
            pipeline=cast(ActionPipeline, _ForbiddenPipeline()),
            runtimes=_RuntimeFactory(DefaultActingScenarioRepository()),
            clock=_ScriptedClock(decision_at),
            lease_duration=lease_duration,
        ).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual("lease_race", outcome.reason_code)
        self.assertEqual(NOW + lease_duration, outcome.retry_at)
        self.assertEqual([], repository.runs)
        self.assertEqual([], repository.commands)
        self.assertEqual([], repository.reply_plans)
        self.assertEqual([], repository.releases)

    def test_a_decision_at_the_commit_margin_boundary_can_enqueue(self) -> None:
        lease_duration = timedelta(seconds=20)
        decision_at = NOW + timedelta(seconds=15)
        repository = _Repository(_Sealed(_snapshot()))

        outcome = _worker(
            repository,
            pipeline=_pipeline(),
            runtimes=_RuntimeFactory(DefaultActingScenarioRepository()),
            clock=_ScriptedClock(decision_at),
            lease_duration=lease_duration,
        ).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.action)
        self.assertEqual([decision_at], repository.record_times)
        self.assertIsNotNone(repository.commands[0])
        self.assertIsNotNone(repository.reply_plans[0])

    def test_fresh_decision_time_does_not_change_action_idempotency_identity(self) -> None:
        recorded: list[tuple[ActionCommand, ReplyPlan, ActiveRunFence]] = []
        for decision_at in (
            NOW + timedelta(seconds=1),
            NOW + timedelta(seconds=2),
        ):
            repository = _Repository(_Sealed(_snapshot()))

            outcome = _worker(
                repository,
                pipeline=_pipeline(),
                runtimes=_RuntimeFactory(DefaultActingScenarioRepository()),
                clock=_ScriptedClock(decision_at),
            ).process_once(NOW)

            self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.action)
            command = repository.commands[0]
            plan = repository.reply_plans[0]
            _, fence, _ = repository.runs[0]
            assert command is not None and plan is not None
            assert fence.action_commit is not None
            recorded.append((command, plan, fence))

        first_command, first_plan, first_fence = recorded[0]
        second_command, second_plan, second_fence = recorded[1]
        self.assertEqual(first_command.command_id, second_command.command_id)
        self.assertEqual(
            first_command.idempotency_key,
            second_command.idempotency_key,
        )
        self.assertEqual(first_plan.plan_id, second_plan.plan_id)
        assert first_fence.action_commit is not None
        assert second_fence.action_commit is not None
        self.assertEqual(
            first_fence.action_commit.action_commit_id,
            second_fence.action_commit.action_commit_id,
        )

    def test_a_subject_lookup_uses_the_sealed_conversation(self) -> None:
        conversations = _Conversations()
        worker = RunLaunchWorker(
            _Repository(_Sealed(_snapshot())),
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=conversations,
            budgets=_Budgets(),
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )

        worker.process_once(NOW)

        self.assertEqual([CONVERSATION], conversations.calls)

    def test_the_run_is_held_to_the_language_the_conversation_chose(self) -> None:
        # One worker serves every tenant and every conversation. A
        # deployment-wide language would hold them all to the same one and
        # refuse every conversation that chose another.
        for language in ("ru", "pl", "de-DE"):
            with self.subTest(language=language):
                factory = _LanguageRecordingFactory()
                worker = RunLaunchWorker(
                    _Repository(_Sealed(_snapshot())),
                    launcher=TurnRunLauncher(
                        runtimes=factory,
                        dependency_lock_factory=default_action_dependency_lock,
                        revisions=_ScriptedRevisions(2),
                    ),
                    conversations=_Conversations(language=language),
                    budgets=_Budgets(),
                    worker_id="worker-1",
                    clock=lambda: NOW,
                    lease_duration=LEASE,
                )

                worker.process_once(NOW)

                self.assertEqual([language], factory.languages)

    def test_the_model_call_ledger_is_opened_before_the_run_starts(self) -> None:
        # The runtime reserves against this ledger and refuses to call a model
        # when it is missing, so a worker that skips it launches nothing at all.
        budgets = _Budgets()
        repository = _Repository(_Sealed(_snapshot()))
        worker = RunLaunchWorker(
            repository,
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=_Conversations(),
            budgets=budgets,
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )

        outcome = worker.process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertEqual([outcome.run_id], budgets.opened)

    def test_an_unavailable_ledger_retries_this_turn_rather_than_the_worker(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))
        worker = RunLaunchWorker(
            repository,
            launcher=_launcher(_ScriptedRevisions(2)),
            conversations=_Conversations(),
            budgets=_Budgets(error=RunLaunchError("run budget is unavailable")),
            worker_id="worker-1",
            clock=lambda: NOW,
            lease_duration=LEASE,
        )

        outcome = worker.process_once(NOW)

        # One unreachable ledger must cost this turn a retry, not take down the
        # tick that serves every other turn behind it.
        self.assertEqual(RunLaunchTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual(["run_launch_error"], repository.releases)
        self.assertEqual(0, len(repository.runs))

    def test_a_launch_failure_is_released_for_retry(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))
        worker = _failing_worker(repository, base_retry_delay=timedelta(seconds=5))

        outcome = worker.process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RETRY_SCHEDULED, outcome.disposition)
        self.assertEqual("run_launch_error", outcome.reason_code)
        self.assertEqual(NOW + timedelta(seconds=5), outcome.retry_at)
        self.assertEqual(["run_launch_error"], repository.releases)
        self.assertEqual(0, len(repository.runs))


class RunLaunchRetryBudgetTests(unittest.TestCase):
    """A turn the launcher can never run must leave the queue instead of circling it."""

    def test_each_attempt_waits_longer_than_the_last(self) -> None:
        for attempt_count, expected in ((1, 5), (2, 10), (3, 20), (4, 40)):
            with self.subTest(attempt_count=attempt_count):
                repository = _Repository(
                    _Sealed(_snapshot(), attempt_count=attempt_count)
                )

                outcome = _failing_worker(repository).process_once(NOW)

                self.assertEqual(
                    RunLaunchTickDisposition.RETRY_SCHEDULED,
                    outcome.disposition,
                )
                self.assertEqual(NOW + timedelta(seconds=expected), outcome.retry_at)

    def test_the_wait_never_exceeds_its_ceiling(self) -> None:
        repository = _Repository(_Sealed(_snapshot(), attempt_count=4))

        outcome = _failing_worker(
            repository,
            max_retry_delay=timedelta(seconds=12),
            max_attempts=99,
        ).process_once(NOW)

        self.assertEqual(NOW + timedelta(seconds=12), outcome.retry_at)

    def test_a_turn_that_spends_its_budget_is_dead_lettered(self) -> None:
        repository = _Repository(_Sealed(_snapshot(), attempt_count=5))

        outcome = _failing_worker(repository, max_attempts=5).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.DEAD_LETTERED, outcome.disposition)
        self.assertEqual("launch_budget_exhausted", outcome.reason_code)
        self.assertEqual(5, outcome.attempt_count)
        self.assertEqual(["launch_budget_exhausted"], repository.dead_letters)
        # Retiring the turn replaces the retry; it does not follow one.
        self.assertEqual([], repository.releases)

    def test_a_dead_lettered_turn_produces_neither_a_run_nor_an_action(self) -> None:
        repository = _Repository(_Sealed(_snapshot(), attempt_count=5))

        outcome = _failing_worker(
            repository,
            max_attempts=5,
            pipeline=_pipeline(),
        ).process_once(NOW)

        self.assertIsNone(outcome.run_id)
        self.assertIsNone(outcome.action)
        self.assertEqual(0, len(repository.runs))
        self.assertEqual(0, len(repository.commands))
        self.assertEqual(0, len(repository.reply_plans))

    def test_the_last_attempt_is_still_attempted(self) -> None:
        # A budget of five means five real launches, not four and a retirement.
        repository = _Repository(_Sealed(_snapshot(), attempt_count=5))

        outcome = _worker(repository).process_once(NOW)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, outcome.disposition)
        self.assertEqual([], repository.dead_letters)

    def test_a_turn_already_dead_lettered_is_refused(self) -> None:
        sealed = _Sealed(_snapshot(), dead_lettered_at=NOW - timedelta(seconds=1))

        class _RetiredTurn(_Repository):
            def claim_sealed_turn(self, **kwargs: object) -> _Sealed:
                sealed.lease_owner = "worker-1"
                sealed.lease_until = NOW + LEASE
                return sealed

        with self.assertRaises(RunLaunchWorkerContractError):
            _worker(_RetiredTurn(sealed)).process_once(NOW)

    def test_a_retirement_the_store_did_not_apply_is_refused(self) -> None:
        class _UnappliedDeadLetter(_Repository):
            def dead_letter(self, **kwargs: object) -> _Sealed:
                return _Sealed(_snapshot())

        repository = _UnappliedDeadLetter(_Sealed(_snapshot(), attempt_count=5))

        with self.assertRaises(RunLaunchWorkerContractError):
            _failing_worker(repository, max_attempts=5).process_once(NOW)


class RunAuditTests(unittest.TestCase):
    """The inspector shows the projection, so the projection must carry the run."""

    def _completed_runtime_and_action(self) -> tuple[
        RunContext, ReadOnlyRuntimeCompleted, ActionPipelineOutcome
    ]:
        snapshot = _snapshot()
        launcher = _launcher(_ScriptedRevisions(2, 2))
        prepared = launcher.prepare(
            snapshot,
            subject=RunSubject(
                tenant_id=TENANT,
                subject_id="user-1",
                revision=7,
            ),
            observed_at=NOW,
        )
        prepared = bind_prepared_model_input(
            prepared,
            model_input=snapshot.text,
            mode="contextual",
        )
        launch = launcher.launch(
            prepared,
            model_input=snapshot.text,
            language="ru",
        )
        runtime = launch.runtime
        assert isinstance(runtime, ReadOnlyRuntimeCompleted)
        verified = prepared.fence.model_copy(
            update={"status": RunStatus.VERIFIED, "run_revision": 3}
        )
        action = _pipeline(conversation_revision=2).run(
            prepared.context,
            runtime.outcome.verification,
            (
                runtime.read_execution.evidence_items
                if runtime.read_execution is not None
                else ()
            ),
            understanding=runtime.understanding.result,
            active_run=verified,
            now=NOW,
        )
        return prepared.context, runtime, action

    def test_the_audit_rejects_runtime_outside_context_scope(self) -> None:
        context, runtime, _ = self._completed_runtime_and_action()
        foreign = runtime.model_copy(update={"tenant_id": "tenant-other"})

        with self.assertRaises(ValueError):
            build_run_audit(
                context=context,
                current_turn_input="нужен оператор\nнужен оператор",
                reason_code="intent_owns_a_granted_action",
                runtime=foreign,
            )

    def test_the_audit_rejects_action_from_another_scope(self) -> None:
        context, runtime, action = self._completed_runtime_and_action()
        foreign = action.model_copy(update={"run_id": "run-other"})

        with self.assertRaises(ValueError):
            build_run_audit(
                context=context,
                current_turn_input="нужен оператор\nнужен оператор",
                reason_code="intent_owns_a_granted_action",
                runtime=runtime,
                action=foreign,
            )

    def test_the_audit_rejects_action_from_another_same_run_verification(self) -> None:
        context, runtime, action = self._completed_runtime_and_action()
        assert action.source_verification_ref is not None
        foreign = action.model_copy(
            update={
                "source_verification_ref": action.source_verification_ref.model_copy(
                    update={"artifact_id": "verification-other"}
                )
            }
        )

        with self.assertRaises(ValueError):
            build_run_audit(
                context=context,
                current_turn_input="нужен оператор\nнужен оператор",
                reason_code="intent_owns_a_granted_action",
                runtime=runtime,
                action=foreign,
            )

    def test_the_audit_rejects_forged_proposal_with_correct_source_reference(self) -> None:
        context, runtime, action = self._completed_runtime_and_action()
        assert action.proposal is not None
        forged_evidence = action.proposal.evidence_refs[0].model_copy(
            update={"artifact_id": "evidence-other"}
        )
        forged = action.model_copy(
            update={
                "proposal": action.proposal.model_copy(
                    update={"evidence_refs": (forged_evidence,)}
                )
            }
        )

        with self.assertRaises(ValueError):
            build_run_audit(
                context=context,
                current_turn_input="нужен оператор\nнужен оператор",
                reason_code="intent_owns_a_granted_action",
                runtime=runtime,
                action=forged,
            )

    def test_the_audit_rejects_forged_store_reply_as_a_business_action(self) -> None:
        context, runtime, action = self._completed_runtime_and_action()
        assert action.proposal is not None
        forged = action.model_copy(
            update={
                "proposal": action.proposal.model_copy(
                    update={"action": ActionName.STORE_REPLY}
                )
            }
        )

        with self.assertRaises(ValueError):
            build_run_audit(
                context=context,
                current_turn_input="нужен оператор\nнужен оператор",
                reason_code="intent_owns_a_granted_action",
                runtime=runtime,
                action=forged,
            )

    def test_the_audit_accepts_the_complete_maximum_size_current_turn(self) -> None:
        current_turn = "ж" * 12_000

        audit = build_run_audit(
            context=fixture_context(model_input=current_turn),
            current_turn_input=current_turn,
            reason_code="read_only_runtime_failed_closed",
            runtime=None,
        )

        self.assertEqual(current_turn, audit.raw_input)

    def test_the_audit_rejects_input_larger_than_the_turn_ceiling(self) -> None:
        with self.assertRaises(ValidationError):
            build_run_audit(
                context=fixture_context(model_input="ж" * 12_001),
                current_turn_input="ж" * 12_001,
                reason_code="read_only_runtime_failed_closed",
                runtime=None,
            )

    def test_the_audit_builder_persists_only_the_explicit_current_turn(self) -> None:
        historical_secret = "historical-message-must-not-enter-the-run-audit"

        audit = build_run_audit(
            context=fixture_context(model_input="current user turn"),
            current_turn_input="current user turn",
            reason_code="read_only_runtime_failed_closed",
            runtime=None,
        )

        self.assertEqual("current user turn", audit.raw_input)
        self.assertNotIn(historical_secret, audit.model_dump_json())

    def test_a_completed_run_records_what_it_actually_decided(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))

        _worker(repository).process_once(NOW)

        audit = repository.audits[0]
        assert audit is not None
        # The sealed turn joins both fragments, and the audit shows the exact
        # text the run reasoned over, not one message of it.
        self.assertEqual("нужен оператор\nнужен оператор", audit.raw_input)
        self.assertEqual("succeeded", audit.understanding.outcome)
        self.assertEqual(
            (IntentId.HUMAN_OPERATOR,),
            tuple(item.intent_id for item in audit.understanding.intents),
        )
        assert audit.verification is not None
        self.assertEqual(
            VerificationDecision.APPROVED,
            audit.verification.aggregate_decision,
        )
        self.assertTrue(
            audit.understanding.usage.parallel_reads_observation_recorded
        )
        self.assertLessEqual(
            audit.understanding.usage.max_parallel_reads_observed,
            len(audit.reads),
        )
        self.assertIsNotNone(audit.response_text)

    def test_the_audit_never_carries_a_raw_evidence_value(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))

        _worker(repository).process_once(NOW)

        audit = repository.audits[0]
        assert audit is not None
        for item in audit.evidence:
            with self.subTest(evidence_id=item.evidence_id):
                # Only identifiers, provenance and counts are projected.
                self.assertNotIn("value", item.model_dump())

    def test_a_superseded_run_records_no_inference_it_never_made(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))

        _worker(repository, revisions=_ScriptedRevisions(9)).process_once(NOW)

        audit = repository.audits[0]
        assert audit is not None
        self.assertEqual("failed_closed", audit.understanding.outcome)
        self.assertEqual((), audit.understanding.intents)
        self.assertIsNone(audit.verification)
        self.assertEqual("late_fragment_before_action_commit", audit.reason_code)

    def test_an_action_run_records_its_authorization(self) -> None:
        repository = _Repository(_Sealed(_snapshot()))

        _worker(repository, pipeline=_pipeline()).process_once(NOW)

        audit = repository.audits[0]
        assert audit is not None
        self.assertIsNotNone(audit.disposition)
        if audit.authorization is not None:
            self.assertEqual(
                ActionName.MARK_OPERATOR_REQUIRED,
                audit.authorization.action,
            )


class TurnUnderstoodTests(unittest.TestCase):
    """Resolved is not the same as favourable, and the counter follows resolved."""

    def test_an_answered_intent_resolves_the_turn(self) -> None:
        item = _evidence(IntentId.BONUS_REQUEST)
        verification = _verification(
            (IntentId.BONUS_REQUEST, VerificationDecision.APPROVED),
            evidence=(item,),
        )

        self.assertTrue(_turn_was_understood(verification))

    def test_a_handoff_still_resolves_the_turn(self) -> None:
        """The system knew what was asked and routed it. Section 49 ends the episode."""

        item = _evidence(IntentId.HUMAN_OPERATOR)
        verification = _verification(
            (IntentId.HUMAN_OPERATOR, VerificationDecision.HANDOFF),
            evidence=(item,),
        )

        self.assertTrue(_turn_was_understood(verification))

    def test_a_turn_sent_back_for_rephrasing_is_unresolved(self) -> None:
        # Built by copy rather than by the shared helper: the helper derives the
        # aggregate from the lattice, and this test needs to state it directly.
        item = _evidence(IntentId.BONUS_REQUEST)
        verification = _verification(
            (IntentId.BONUS_REQUEST, VerificationDecision.APPROVED),
            evidence=(item,),
        ).model_copy(update={"aggregate_decision": VerificationDecision.NEEDS_CLARIFICATION})

        self.assertFalse(_turn_was_understood(verification))

    def test_a_turn_carrying_only_the_unknown_intent_is_unresolved(self) -> None:
        item = _evidence(IntentId.UNKNOWN)
        verification = _verification(
            (IntentId.UNKNOWN, VerificationDecision.HANDOFF),
            evidence=(item,),
        )

        self.assertFalse(_turn_was_understood(verification))


class RunLaunchContractTests(unittest.TestCase):
    def test_a_turn_leased_by_another_worker_is_refused(self) -> None:
        sealed = _Sealed(_snapshot())

        class _ForeignLease(_Repository):
            def claim_sealed_turn(self, **kwargs: object) -> _Sealed:
                sealed.lease_owner = "worker-9"
                return sealed

        with self.assertRaises(RunLaunchWorkerContractError):
            _worker(_ForeignLease(sealed)).process_once(NOW)

    def test_a_turn_that_is_not_due_is_refused(self) -> None:
        sealed = _Sealed(_snapshot(), available_at=NOW + timedelta(seconds=30))

        class _EarlyTurn(_Repository):
            def claim_sealed_turn(self, **kwargs: object) -> _Sealed:
                return sealed

        with self.assertRaises(RunLaunchWorkerContractError):
            _worker(_EarlyTurn(sealed)).process_once(NOW)

    def test_a_cross_tenant_snapshot_is_refused(self) -> None:
        sealed = _Sealed(_snapshot())
        sealed.tenant_id = "tenant-b"

        class _ForeignTurn(_Repository):
            def claim_sealed_turn(self, **kwargs: object) -> _Sealed:
                sealed.lease_owner = "worker-1"
                sealed.lease_until = NOW + LEASE
                return sealed

        with self.assertRaises(RunLaunchWorkerContractError):
            _worker(_ForeignTurn(sealed)).process_once(NOW)

    def test_worker_configuration_is_validated(self) -> None:
        for kwargs in (
            {"lease_duration": timedelta(0)},
            {"base_retry_delay": timedelta(seconds=-1)},
            {"max_retry_delay": timedelta(seconds=1), "base_retry_delay": timedelta(seconds=5)},
            {"max_attempts": 0},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                RunLaunchWorker(
                    _Repository(None),
                    launcher=_launcher(_ScriptedRevisions(2)),
                    conversations=_Conversations(),
                    budgets=_Budgets(),
                    worker_id="worker-1",
                    clock=lambda: NOW,
                    **kwargs,
                )

    def test_an_idle_tick_cannot_identify_work(self) -> None:
        with self.assertRaises(ValidationError):
            RunLaunchTickOutcome(
                disposition=RunLaunchTickDisposition.IDLE,
                tenant_id=TENANT,
                turn_id="turn-1",
            )

    def test_a_superseded_run_cannot_report_an_action(self) -> None:
        with self.assertRaises(ValidationError):
            RunLaunchTickOutcome(
                disposition=RunLaunchTickDisposition.RUN_SUPERSEDED,
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
                turn_id="turn-1",
                run_id="run-1",
                reason_code="late_fragment_before_action_commit",
                action=ActionPipelineDisposition.ENQUEUED,
            )

    def test_only_a_retry_carries_a_retry_time(self) -> None:
        with self.assertRaises(ValidationError):
            RunLaunchTickOutcome(
                disposition=RunLaunchTickDisposition.RUN_COMPLETED,
                tenant_id=TENANT,
                conversation_id=CONVERSATION,
                turn_id="turn-1",
                run_id="run-1",
                reason_code="read_only_run_completed",
                retry_at=NOW,
            )


if __name__ == "__main__":
    unittest.main()
