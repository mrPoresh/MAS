"""Drive one message through every tick that stands between it and a mutation.

Each tick is covered on its own elsewhere, with fakes on both sides. This test
asks the only question those cannot: does a real message actually produce a
business receipt, a receipt-backed delivery child, and one outbound reply.

It is deliberately end to end and deliberately narrow - one conversation, one
intent, one action. Its job is to fail when a link in the chain is unwired, not
to re-check what the unit tests already prove about each link.
"""

from __future__ import annotations

import json
import os
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Lock
from typing import Any, cast
from uuid import uuid4

from bson import Decimal128
from intent_platform.application.action_executors import (
    MarkOperatorRequiredExecutor,
    RequestBonusExecutor,
    StoreReplyExecutor,
)
from intent_platform.application.default_action_policies import (
    default_action_dependency_lock,
    default_action_scenario,
)
from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    ModelUsageMetadata,
    StructuredModelResponse,
)
from intent_platform.application.outbox import (
    ActionOutboxWorker,
    OutboxTickDisposition,
    OutboxTickOutcome,
)
from intent_platform.application.run_launch_worker import RunLaunchTickDisposition
from intent_platform.application.run_timing import MIN_ACTION_RUN_LEASE
from intent_platform.application.scenario_lifecycle import (
    ScenarioLifecycleApplicationService,
)
from intent_platform.application.scenario_versions import (
    ACTION_RUNTIME_ASSIGNMENT,
    immutable_scenario_definition,
)
from intent_platform.application.turn_worker import (
    TurnAssemblyTickDisposition,
    TurnAssemblyWorker,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ActionName, ReceiptStatus
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioAdminRole,
)
from intent_platform.observability import FlowEvent, FlowRecorder, set_flow_recorder
from intent_platform.storage.identity import UserRecord, user_document_payload
from intent_platform.storage.ingress_models import (
    InboundPersistRequest,
    TrustedIdentityPin,
)
from intent_platform.storage.mongo_ingress import MongoIngressRepository
from intent_platform.storage.mongo_inspection import MongoRunInspectionRepository
from intent_platform.storage.mongo_mutations import (
    MongoOperatorHandoff,
    MongoReplyStore,
    MongoSubjectRoles,
)
from intent_platform.storage.mongo_outbox import MongoActionOutboxRepository
from intent_platform.storage.mongo_scenarios import MongoScenarioVersionRepository
from intent_platform.storage.outbox_codec import (
    outbox_entry_from_document,
    receipt_record_from_document,
)
from intent_platform.storage.run_codec import run_record_from_document
from intent_platform.worker.action_path import (
    RoutingActionExecutor,
    build_outbox_worker,
    build_run_launch_worker,
)
from pymongo import MongoClient

LIVE_TEST_ENV = "MAS_RUN_LIVE_MONGO_TESTS"
DEFAULT_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
EMAIL = "end-to-end@example.test"
USER_ID = "user-end-to-end"

TOUCHED_COLLECTIONS = (
    "conversation_bindings",
    "ingress_receipts",
    "assembly_events",
    "turn_candidates",
    "turn_snapshots",
    "messages",
    "conversations",
    "users",
    "runs",
    "run_budgets",
    "action_commands",
    "action_mutations",
    "execution_receipts",
    "scenario_versions",
    "scenario_assignments",
    "scenario_lifecycle_receipts",
)


class _AdvancingUtcClock:
    """Return a strictly increasing UTC instant for every runtime stage."""

    def __init__(
        self,
        *,
        after: datetime,
        step: timedelta = timedelta(milliseconds=100),
    ) -> None:
        if after.tzinfo is None or after.utcoffset() is None:
            raise ValueError("advancing clock requires a timezone-aware start")
        if step <= timedelta(0):
            raise ValueError("advancing clock requires a positive step")
        self._current = after.astimezone(UTC)
        self._step = step
        self._observations: list[datetime] = []
        self._lock = Lock()

    def __call__(self) -> datetime:
        # Evidence readers may execute on a pool thread. Serializing the counter
        # keeps the test deterministic without pretending those stages share the
        # launch tick's timestamp.
        with self._lock:
            self._current += self._step
            self._observations.append(self._current)
            return self._current

    @property
    def observations(self) -> tuple[datetime, ...]:
        with self._lock:
            return tuple(self._observations)


def _intent_response(
    intent_id: str,
    *,
    explicit_action_requested: bool = True,
) -> StructuredModelResponse:
    """The only inference in the chain, pinned so the rest stays deterministic."""

    return StructuredModelResponse(
        output_json=json.dumps(
            {
                "language": "ru",
                "semantic_status": "complete",
                "intents": [
                    {
                        "intent_id": intent_id,
                        "confidence": 0.98,
                        "explicit_action_requested": explicit_action_requested,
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


@unittest.skipUnless(
    os.environ.get(LIVE_TEST_ENV) == "1",
    f"set {LIVE_TEST_ENV}=1 to run against the local replica set",
)
class LiveActionPathEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.uri = os.environ.get("MAS_MONGO_URI", DEFAULT_URI)
        self.database_name = os.environ.get("MAS_MONGO_DATABASE", "intent_platform")
        # A tenant of its own, so the test neither sees nor disturbs real data.
        self.tenant_id = f"live-e2e-{uuid4().hex}"
        self.client: MongoClient[dict[str, Any]] = MongoClient(
            self.uri,
            tz_aware=True,
            serverSelectionTimeoutMS=2_000,
        )
        self.database = self.client[self.database_name]
        # Cleanups run last-registered-first, so the client must be registered
        # before the delete that still needs it.
        self.addCleanup(self.client.close)
        self.addCleanup(self._drop_tenant)

    def _drop_tenant(self) -> None:
        for name in TOUCHED_COLLECTIONS:
            self.database[name].delete_many({"tenant_id": self.tenant_id})

    def _seed_subject(self, now: datetime) -> None:
        record = UserRecord(
            tenant_id=self.tenant_id,
            user_id=USER_ID,
            email=EMAIL,
            country="PL",
            roles=(),
            turnover=Decimal("0"),
            total_deposit=Decimal("0"),
            is_active=True,
            revision=1,
            created_at=now,
            updated_at=now,
        )
        payload = dict(user_document_payload(record))
        for field in ("turnover", "total_deposit"):
            payload[field] = Decimal128(str(payload[field]))
        self.database["users"].insert_one(payload)

    def _seed_action_scenario(self, now: datetime) -> None:
        repository = MongoScenarioVersionRepository(
            cast(Any, self.database),
            cast(Any, self.client),
            tenant_id=self.tenant_id,
            assignment_key=ACTION_RUNTIME_ASSIGNMENT,
        )
        service = ScenarioLifecycleApplicationService(store_factory=lambda tenant_id: repository)
        principal = ScenarioAdminPrincipal(
            tenant_id=self.tenant_id,
            actor_id="live-e2e-owner",
            role=ScenarioAdminRole.OWNER,
            authenticator_ref=VersionedRef(
                kind="authenticator",
                definition_id="live-e2e",
                version="1.0.0",
                fingerprint=fingerprint_text("authenticator:live-e2e:1.0.0"),
            ),
            authenticated_at=now,
        )
        definition = immutable_scenario_definition(
            default_action_scenario(self.tenant_id, model_name="gpt-5.6-luna")
        )
        created = service.create_draft(
            principal=principal,
            definition=definition,
            idempotency_key="live-e2e-create-action-scenario",
            now=now,
        )
        published = service.publish(
            principal=principal,
            scenario_ref=definition.scenario_ref,
            expected_revision=created.after_revision,
            idempotency_key="live-e2e-publish-action-scenario",
            now=now,
        )
        activated = service.activate(
            principal=principal,
            scenario_ref=definition.scenario_ref,
            expected_revision=published.after_revision,
            idempotency_key="live-e2e-activate-action-scenario",
            now=now,
        )
        self.assertEqual(ReceiptStatus.COMPLETED, activated.status)

    def test_bonus_request_reaches_one_truthful_outbound_reply(self) -> None:
        self._drive_action(
            message_text="Хочу получить бонус",
            intent_id="bonus_request",
            conversation_key="bonus-end-to-end",
            expected_action="request_bonus",
        )

    def test_bonus_recovery_round_trips_non_millisecond_projection_time(self) -> None:
        self._drive_action(
            message_text="Хочу получить бонус",
            intent_id="bonus_request",
            conversation_key="bonus-expired-lease-recovery",
            expected_action="request_bonus",
            recover_after_mutation_crash=True,
        )

    def test_operator_request_reaches_one_truthful_outbound_reply(self) -> None:
        self._drive_action(
            message_text="Соедините меня с оператором",
            intent_id="human_operator",
            conversation_key="operator-end-to-end",
            expected_action="mark_operator_required",
        )

    def test_bonus_status_follow_up_uses_delivered_history_without_a_second_bonus(self) -> None:
        """A contextual follow-up may answer, but history can never repeat the action."""

        conversation_key = "bonus-context-follow-up"
        self._drive_action(
            message_text="Хочу получить бонус",
            intent_id="bonus_request",
            conversation_key=conversation_key,
            expected_action="request_bonus",
        )
        scope = {"tenant_id": self.tenant_id}
        binding = self.database["conversation_bindings"].find_one(
            {**scope, "source": "live_e2e", "conversation_key": conversation_key}
        )
        self.assertIsNotNone(binding)
        assert binding is not None
        conversation_id = binding["conversation_id"]
        first_outbound = self.database["messages"].find_one(
            {**scope, "conversation_id": conversation_id, "direction": "outbound"}
        )
        self.assertIsNotNone(first_outbound)
        assert first_outbound is not None
        received_at = first_outbound["created_at"] + timedelta(seconds=1)

        ingress = MongoIngressRepository(
            cast(Any, self.database),
            client=cast(Any, self.client),
            tenant_id=self.tenant_id,
            owns_client=False,
        )
        ingress.persist(
            InboundPersistRequest(
                source="live_e2e",
                source_event_id=f"event-{uuid4().hex}",
                conversation_key=conversation_key,
                identity=TrustedIdentityPin.from_trusted_email(
                    user_id=USER_ID,
                    email=EMAIL,
                ),
                source_language="ru",
                message_text="Когда я его получу?",
                received_at=received_at,
                idempotency_key=f"idempotency-{uuid4().hex}",
            )
        )
        assembled_at = received_at + timedelta(seconds=2)
        assembly = TurnAssemblyWorker(ingress, worker_id="e2e-follow-up-assembly")
        self.assertEqual(
            TurnAssemblyTickDisposition.EVENT_APPLIED,
            assembly.process_once(assembled_at).disposition,
        )
        self.assertEqual(
            TurnAssemblyTickDisposition.TURN_COMPLETED,
            assembly.process_once(assembled_at).disposition,
        )

        gateway = DeterministicFakeModelGateway(
            (
                _intent_response(
                    "bonus_request_status",
                    explicit_action_requested=False,
                ),
            )
        )
        launch_tick_at = assembled_at + timedelta(milliseconds=100)
        runtime_clock = _AdvancingUtcClock(after=launch_tick_at)
        launch = build_run_launch_worker(
            database=self.database,
            shared_client=self.client,
            gateway=gateway,
            tenant_id=self.tenant_id,
            worker_id="e2e-follow-up-launch",
            model_name="gpt-5.6-luna",
            lease_duration=MIN_ACTION_RUN_LEASE,
            retry_delay=timedelta(seconds=5),
            model_input_mode="contextual",
            business_actions_enabled=True,
            clock=runtime_clock,
        )
        launched = launch.process_once(launch_tick_at)
        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, launched.disposition)
        self.assertEqual(1, len(gateway.calls))

        model_input = json.loads(gateway.calls[0].input_text)
        self.assertEqual("ru", model_input["expected_response_language"])
        self.assertEqual(
            ["Хочу получить бонус", first_outbound["text"]],
            [item["text"] for item in model_input["history"]],
        )
        self.assertEqual(
            ["Когда я его получу?"],
            [item["text"] for item in model_input["current_user_turn"]],
        )

        decision_at = runtime_clock.observations[-1]
        outbox = build_outbox_worker(
            database=self.database,
            shared_client=self.client,
            tenant_id=self.tenant_id,
            worker_id="e2e-follow-up-outbox",
            lease_duration=timedelta(seconds=60),
            retry_delay=timedelta(seconds=5),
        )
        delivered = outbox.process_once(decision_at + timedelta(seconds=1))
        drained = outbox.process_once(decision_at + timedelta(seconds=1))
        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, delivered.disposition)
        self.assertEqual(OutboxTickDisposition.IDLE, drained.disposition)

        request_bonus_commands = self.database["action_commands"].count_documents(
            {**scope, "command.action": "request_bonus"}
        )
        self.assertEqual(1, request_bonus_commands)
        self.assertEqual(
            1,
            self.database["action_mutations"].count_documents(
                {**scope, "mutation_kind": "subject_role_grant"}
            ),
        )
        user = self.database["users"].find_one({**scope, "user_id": USER_ID})
        assert user is not None
        self.assertEqual(2, user["revision"])
        self.assertEqual(1, user["roles"].count("bonus_req"))
        outbound = list(
            self.database["messages"].find(
                {**scope, "conversation_id": conversation_id, "direction": "outbound"}
            ).sort("sequence", 1)
        )
        self.assertEqual(2, len(outbound))
        self.assertIn("рассматривается", outbound[-1]["text"])

    def test_shadow_mode_observes_real_history_but_calls_model_with_legacy_turn(self) -> None:
        """Shadow reads and measures context without changing inference or acting twice."""

        conversation_key = "bonus-shadow-follow-up"
        self._drive_action(
            message_text="Хочу получить бонус",
            intent_id="bonus_request",
            conversation_key=conversation_key,
            expected_action="request_bonus",
        )
        scope = {"tenant_id": self.tenant_id}
        binding = self.database["conversation_bindings"].find_one(
            {**scope, "source": "live_e2e", "conversation_key": conversation_key}
        )
        self.assertIsNotNone(binding)
        assert binding is not None
        conversation_id = binding["conversation_id"]
        first_outbound = self.database["messages"].find_one(
            {**scope, "conversation_id": conversation_id, "direction": "outbound"}
        )
        self.assertIsNotNone(first_outbound)
        assert first_outbound is not None

        follow_up = "Когда я его получу?"
        received_at = first_outbound["created_at"] + timedelta(seconds=1)
        ingress = MongoIngressRepository(
            cast(Any, self.database),
            client=cast(Any, self.client),
            tenant_id=self.tenant_id,
            owns_client=False,
        )
        ingress.persist(
            InboundPersistRequest(
                source="live_e2e",
                source_event_id=f"event-{uuid4().hex}",
                conversation_key=conversation_key,
                identity=TrustedIdentityPin.from_trusted_email(
                    user_id=USER_ID,
                    email=EMAIL,
                ),
                source_language="ru",
                message_text=follow_up,
                received_at=received_at,
                idempotency_key=f"idempotency-{uuid4().hex}",
            )
        )
        assembled_at = received_at + timedelta(seconds=2)
        assembly = TurnAssemblyWorker(ingress, worker_id="e2e-shadow-assembly")
        self.assertEqual(
            TurnAssemblyTickDisposition.EVENT_APPLIED,
            assembly.process_once(assembled_at).disposition,
        )
        self.assertEqual(
            TurnAssemblyTickDisposition.TURN_COMPLETED,
            assembly.process_once(assembled_at).disposition,
        )

        events: list[FlowEvent] = []

        class _Capture:
            def export(self, event: FlowEvent) -> None:
                events.append(event)

        recorder = FlowRecorder(
            service="worker",
            environment="live-test",
            exporter=_Capture(),
        )
        set_flow_recorder(recorder)
        self.addCleanup(set_flow_recorder, None)
        self.addCleanup(recorder.close)

        gateway = DeterministicFakeModelGateway(
            (
                _intent_response(
                    "bonus_request_status",
                    explicit_action_requested=False,
                ),
            )
        )
        request_bonus_commands_before = self.database["action_commands"].count_documents(
            {**scope, "command.action": "request_bonus"}
        )
        bonus_mutations_before = self.database["action_mutations"].count_documents(
            {**scope, "mutation_kind": "subject_role_grant"}
        )
        launch_tick_at = assembled_at + timedelta(milliseconds=100)
        runtime_clock = _AdvancingUtcClock(after=launch_tick_at)
        launch = build_run_launch_worker(
            database=self.database,
            shared_client=self.client,
            gateway=gateway,
            tenant_id=self.tenant_id,
            worker_id="e2e-shadow-launch",
            model_name="gpt-5.6-luna",
            lease_duration=MIN_ACTION_RUN_LEASE,
            retry_delay=timedelta(seconds=5),
            model_input_mode="shadow",
            business_actions_enabled=True,
            clock=runtime_clock,
        )
        launched = launch.process_once(launch_tick_at)

        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, launched.disposition)
        self.assertEqual(1, len(gateway.calls))
        self.assertEqual(
            follow_up,
            gateway.calls[0].input_text,
            "shadow mode must preserve the exact legacy current-turn model input",
        )

        context_finished = next(
            event for event in events if event.event == "model.input.context.finished"
        )
        selected = next(event for event in events if event.event == "model.input.selected")
        self.assertEqual("completed", context_finished.status)
        self.assertEqual("shadow", context_finished.model_input_mode)
        self.assertIsNotNone(context_finished.duration_ms)
        assert context_finished.duration_ms is not None
        self.assertGreaterEqual(context_finished.duration_ms, 0)
        self.assertEqual("shadowed", selected.status)
        self.assertEqual("shadow", selected.model_input_mode)
        self.assertEqual(2, selected.history_message_count)
        self.assertEqual(1, selected.current_turn_message_count)
        self.assertEqual(len(follow_up), selected.current_turn_character_count)
        self.assertEqual(3, selected.current_turn_sequence_from)
        self.assertEqual(3, selected.current_turn_sequence_to)
        self.assertNotIn(
            "model_input_fingerprint",
            selected.model_dump(mode="json"),
            "normal telemetry must not expose a content-derived cross-tenant correlator",
        )

        self.assertEqual(
            request_bonus_commands_before,
            self.database["action_commands"].count_documents(
                {**scope, "command.action": "request_bonus"}
            ),
        )
        self.assertEqual(
            bonus_mutations_before,
            self.database["action_mutations"].count_documents(
                {**scope, "mutation_kind": "subject_role_grant"}
            ),
            "context history must not authorize a second bonus mutation",
        )

    def _drive_action(
        self,
        *,
        message_text: str,
        intent_id: str,
        conversation_key: str,
        expected_action: str,
        recover_after_mutation_crash: bool = False,
    ) -> None:
        if recover_after_mutation_crash and expected_action != "request_bonus":
            raise ValueError("the mutation-crash recovery case is bonus-specific")
        received_at = datetime.now(UTC).replace(microsecond=0)
        self._seed_subject(received_at)
        self._seed_action_scenario(received_at)

        ingress = MongoIngressRepository(
            cast(Any, self.database),
            client=cast(Any, self.client),
            tenant_id=self.tenant_id,
            owns_client=False,
        )
        receipt = ingress.persist(
            InboundPersistRequest(
                source="live_e2e",
                source_event_id=f"event-{uuid4().hex}",
                conversation_key=conversation_key,
                identity=TrustedIdentityPin.from_trusted_email(
                    user_id=USER_ID,
                    email=EMAIL,
                ),
                source_language="ru",
                message_text=message_text,
                received_at=received_at,
                idempotency_key=f"idempotency-{uuid4().hex}",
            )
        )

        # Tick 1: advance only to the real quiet-window boundary. The launch tick
        # then starts after sealing, while every runtime observation advances
        # independently from that tick rather than borrowing one frozen future
        # timestamp for the whole run.
        assembled_at = received_at + timedelta(seconds=2)
        assembly = TurnAssemblyWorker(ingress, worker_id="e2e-assembly")
        self.assertEqual(
            TurnAssemblyTickDisposition.EVENT_APPLIED,
            assembly.process_once(assembled_at).disposition,
        )
        self.assertEqual(
            TurnAssemblyTickDisposition.TURN_COMPLETED,
            assembly.process_once(assembled_at).disposition,
        )

        # Tick 2: understanding, verification, policy, commit and the outbox row.
        launch_tick_at = assembled_at + timedelta(milliseconds=100)
        runtime_clock = _AdvancingUtcClock(after=launch_tick_at)
        launch = build_run_launch_worker(
            database=self.database,
            shared_client=self.client,
            gateway=DeterministicFakeModelGateway((_intent_response(intent_id),)),
            tenant_id=self.tenant_id,
            worker_id="e2e-launch",
            model_name="gpt-5.6-luna",
            lease_duration=MIN_ACTION_RUN_LEASE,
            retry_delay=timedelta(seconds=5),
            clock=runtime_clock,
        )
        launched = launch.process_once(launch_tick_at)
        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, launched.disposition)
        self.assertIsNotNone(launched.run_id)

        observations = runtime_clock.observations
        self.assertGreaterEqual(
            len(observations),
            7,
            "the live path did not observe runtime, Evidence, verification, and decision clocks",
        )
        self.assertTrue(
            all(left < right for left, right in zip(observations, observations[1:], strict=False)),
            "the injected UTC clock must advance strictly between stages",
        )
        decision_at = observations[-1]
        self.assertTrue(
            all(launch_tick_at < item < decision_at for item in observations[:-1]),
            "runtime, Evidence, and verification must precede the action decision",
        )
        self.assertLess(
            decision_at,
            launch_tick_at + timedelta(seconds=60),
            "the scripted decision must remain inside the immutable run deadline",
        )

        # Ticks 3-4: business command, then its receipt-backed StoreReply child.
        # The bonus adapter deliberately observes a commit after the outbox tick.
        # A synthetic future dispatch used to hide that real-clock ordering and
        # allowed delivery projection to be stamped before its source Receipt.
        dispatched_at = decision_at + timedelta(seconds=1)
        mutation_clock: _AdvancingUtcClock | None = None
        if expected_action == "request_bonus":
            mutation_clock = _AdvancingUtcClock(
                after=dispatched_at,
                step=(
                    timedelta(microseconds=100_123)
                    if recover_after_mutation_crash
                    else timedelta(milliseconds=100)
                ),
            )
            repository, executor = self._clocked_outbox_parts(role_clock=mutation_clock)
            if recover_after_mutation_crash:
                business, delivery, drained = self._recover_after_mutation_crash(
                    repository=repository,
                    executor=executor,
                    dispatched_at=dispatched_at,
                    run_id=launched.run_id,
                    mutation_clock=mutation_clock,
                )
            else:
                outbox = ActionOutboxWorker(
                    repository,
                    executor,
                    worker_id="e2e-outbox",
                    lease_duration=timedelta(seconds=60),
                    base_retry_delay=timedelta(seconds=5),
                )
                business = outbox.process_once(dispatched_at)
                observations = mutation_clock.observations
                self.assertGreaterEqual(len(observations), 2)
                self.assertGreater(observations[0], dispatched_at)
                execution = self.database["execution_receipts"].find_one(
                    {"tenant_id": self.tenant_id, "run_id": launched.run_id}
                )
                self.assertIsNotNone(execution)
                assert execution is not None
                receipt_created_at = execution["receipt"]["meta"]["created_at"]
                self.assertGreater(receipt_created_at, dispatched_at)
                delivery = outbox.process_once(receipt_created_at)
                drained = outbox.process_once(receipt_created_at)
        else:
            outbox = build_outbox_worker(
                database=self.database,
                shared_client=self.client,
                tenant_id=self.tenant_id,
                worker_id="e2e-outbox",
                lease_duration=timedelta(seconds=60),
                retry_delay=timedelta(seconds=5),
            )
            business = outbox.process_once(dispatched_at)
            delivery = outbox.process_once(dispatched_at)
            drained = outbox.process_once(dispatched_at)
        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, business.disposition)
        self.assertEqual(OutboxTickDisposition.COMMAND_EXECUTED, delivery.disposition)
        self.assertEqual(
            OutboxTickDisposition.IDLE,
            drained.disposition,
            "the business and StoreReply commands must leave no duplicate work",
        )

        self._assert_the_chain_completed(
            receipt.conversation_id,
            launched.run_id,
            expected_action=expected_action,
            launch_tick_at=launch_tick_at,
            decision_at=decision_at,
        )

    def _clocked_outbox_parts(
        self,
        *,
        role_clock: Callable[[], datetime],
    ) -> tuple[MongoActionOutboxRepository, RoutingActionExecutor]:
        lock = default_action_dependency_lock()
        bindings = {binding.action: binding for binding in lock.action_bindings}
        executors = (
            RequestBonusExecutor(
                roles=MongoSubjectRoles(
                    cast(Any, self.database),
                    tenant_id=self.tenant_id,
                    client=cast(Any, self.client),
                    clock=role_clock,
                ),
                binding=bindings[ActionName.REQUEST_BONUS],
            ),
            MarkOperatorRequiredExecutor(
                handoff=MongoOperatorHandoff(
                    cast(Any, self.database),
                    tenant_id=self.tenant_id,
                    client=cast(Any, self.client),
                ),
                binding=bindings[ActionName.MARK_OPERATOR_REQUIRED],
            ),
            StoreReplyExecutor(
                replies=MongoReplyStore(
                    cast(Any, self.client),
                    cast(Any, self.database),
                    tenant_id=self.tenant_id,
                    clock=role_clock,
                ),
                binding=bindings[ActionName.STORE_REPLY],
            ),
        )
        repository = MongoActionOutboxRepository(
            cast(Any, self.database),
            cast(Any, self.client),
            tenant_id=self.tenant_id,
        )
        executor = RoutingActionExecutor({item.binding.binding_ref: item for item in executors})
        return repository, executor

    def _recover_after_mutation_crash(
        self,
        *,
        repository: MongoActionOutboxRepository,
        executor: RoutingActionExecutor,
        dispatched_at: datetime,
        run_id: str | None,
        mutation_clock: _AdvancingUtcClock,
    ) -> tuple[OutboxTickOutcome, OutboxTickOutcome, OutboxTickOutcome]:
        self.assertIsNotNone(run_id)
        lease_duration = timedelta(seconds=2)
        lease_until = dispatched_at + lease_duration
        leased = repository.claim_due_command(
            worker_id="e2e-crashed-outbox",
            now=dispatched_at,
            lease_until=lease_until,
        )
        self.assertIsNotNone(leased)
        assert leased is not None

        # Simulate a process death after the business transaction committed but
        # before execution_receipts/run/command completion could be persisted.
        orphan_receipt = executor.execute(leased.command, now=dispatched_at)
        self.assertGreater(orphan_receipt.meta.created_at, dispatched_at)
        self.assertEqual(
            1, self.database["action_mutations"].count_documents({"tenant_id": self.tenant_id})
        )
        self.assertEqual(
            0, self.database["execution_receipts"].count_documents({"tenant_id": self.tenant_id})
        )
        user = self.database["users"].find_one({"tenant_id": self.tenant_id, "user_id": USER_ID})
        assert user is not None
        self.assertEqual(2, user["revision"])
        self.assertEqual(1, user["roles"].count("bonus_req"))

        recovered_at = lease_until + timedelta(microseconds=1_001)
        self.assertNotEqual(0, recovered_at.microsecond % 1_000)
        self.assertLess(recovered_at, leased.command.deadline_at)
        replay_clock = _AdvancingUtcClock(after=recovered_at)
        recovered_repository, recovered_executor = self._clocked_outbox_parts(
            role_clock=replay_clock
        )
        recovered = ActionOutboxWorker(
            recovered_repository,
            recovered_executor,
            worker_id="e2e-recovered-outbox",
            lease_duration=lease_duration,
            base_retry_delay=timedelta(seconds=1),
        )
        business = recovered.process_once(recovered_at)
        self.assertEqual(2, business.attempt_count)
        self.assertEqual(
            (),
            replay_clock.observations,
            "exact mutation replay must not request another authoritative write time",
        )
        persisted = self.database["execution_receipts"].find_one(
            {"tenant_id": self.tenant_id, "run_id": run_id}
        )
        self.assertIsNotNone(persisted)
        assert persisted is not None
        self.assertEqual(orphan_receipt.receipt_id, persisted["receipt_id"])
        bson_receipt_created_at = orphan_receipt.meta.created_at.replace(
            microsecond=(orphan_receipt.meta.created_at.microsecond // 1_000) * 1_000
        )
        self.assertEqual(
            bson_receipt_created_at,
            persisted["receipt"]["meta"]["created_at"],
        )

        child_command_document = self.database["action_commands"].find_one(
            {
                "tenant_id": self.tenant_id,
                "run_id": {"$ne": run_id},
                "command.action": "store_reply",
            }
        )
        child_run_document = self.database["runs"].find_one(
            {
                "tenant_id": self.tenant_id,
                "run_id": {"$ne": run_id},
                "command.action": "store_reply",
            }
        )
        self.assertIsNotNone(child_command_document)
        self.assertIsNotNone(child_run_document)
        assert child_command_document is not None
        assert child_run_document is not None
        child_entry = outbox_entry_from_document(child_command_document)
        child_run = run_record_from_document(child_run_document)
        self.assertEqual(child_run.command, child_entry.command)
        self.assertEqual(child_run.created_at, child_entry.created_at)
        self.assertEqual(0, child_run.created_at.microsecond % 1_000)

        delivery_at = child_entry.available_at
        delivery = recovered.process_once(delivery_at)
        drained = recovered.process_once(delivery_at)
        recovered_user = self.database["users"].find_one(
            {"tenant_id": self.tenant_id, "user_id": USER_ID}
        )
        assert recovered_user is not None
        self.assertEqual(1, recovered_user["roles"].count("bonus_req"))
        self.assertEqual(
            2, self.database["action_mutations"].count_documents({"tenant_id": self.tenant_id})
        )
        return business, delivery, drained

    def _assert_the_chain_completed(
        self,
        conversation_id: str,
        run_id: str | None,
        *,
        expected_action: str,
        launch_tick_at: datetime,
        decision_at: datetime,
    ) -> None:
        scope = {"tenant_id": self.tenant_id}

        run = self.database["runs"].find_one({**scope, "run_id": run_id})
        self.assertIsNotNone(run, "the run recorded nothing; its ledger may share a collection")
        assert run is not None
        context = run.get("context")
        assert isinstance(context, dict)
        fence = run.get("fence")
        assert isinstance(fence, dict)
        self.assertEqual("completed", fence.get("status"))
        self.assertIsNotNone(run.get("receipt"))
        self.assertGreater(decision_at, launch_tick_at)
        self.assertEqual(decision_at, run["created_at"])
        self.assertEqual(decision_at, run["reply_plan"]["meta"]["created_at"])
        self.assertLess(decision_at, context["deadline_at"])

        command = self.database["action_commands"].find_one({**scope, "run_id": run_id})
        self.assertIsNotNone(command, "no command was enqueued for the approved action request")
        assert command is not None
        self.assertEqual("completed", command["status"])
        self.assertEqual(expected_action, command["command"]["action"])
        self.assertEqual(decision_at, command["created_at"])
        self.assertEqual(decision_at, command["command"]["meta"]["created_at"])

        execution = self.database["execution_receipts"].find_one({**scope, "run_id": run_id})
        self.assertIsNotNone(execution, "the command completed without leaving a receipt")
        assert execution is not None
        self.assertEqual("completed", execution["receipt"]["status"])

        user = self.database["users"].find_one({**scope, "user_id": USER_ID})
        assert user is not None
        if expected_action == "request_bonus":
            self.assertIn("bonus_req", user["roles"])
            self.assertEqual(
                2,
                user["revision"],
                "a bonus mutation must move the subject revision",
            )
        else:
            self.assertNotIn("bonus_req", user["roles"])
            self.assertEqual(1, user["revision"])

        conversation = self.database["conversations"].find_one(
            {**scope, "conversation_id": conversation_id}
        )
        assert conversation is not None
        self.assertEqual(
            expected_action == "mark_operator_required",
            conversation.get("requires_operator"),
        )
        episode = conversation.get("clarification_episode")
        assert isinstance(episode, dict)
        self.assertEqual(
            ("idle", 0, context.get("conversation_revision")),
            (
                episode.get("status"),
                episode.get("consecutive_unresolved_turns"),
                episode.get("last_counted_revision"),
            ),
            "an understood turn must leave the clarification episode closed",
        )

        child_runs = list(
            self.database["runs"].find(
                {
                    **scope,
                    "run_id": {"$ne": run_id},
                    "command.action": "store_reply",
                }
            )
        )
        self.assertEqual(
            1,
            len(child_runs),
            "one completed business action must create exactly one delivery child",
        )
        child_run = child_runs[0]
        self.assertEqual("completed", child_run["fence"]["status"])
        child_run_id = child_run["run_id"]
        child_command = self.database["action_commands"].find_one({**scope, "run_id": child_run_id})
        self.assertIsNotNone(child_command)
        assert child_command is not None
        self.assertEqual("store_reply", child_command["command"]["action"])
        self.assertEqual("completed", child_command["status"])
        child_execution = self.database["execution_receipts"].find_one(
            {**scope, "run_id": child_run_id}
        )
        self.assertIsNotNone(child_execution, "StoreReply completed without a receipt")
        assert child_execution is not None
        self.assertEqual("completed", child_execution["receipt"]["status"])
        decoded_child = run_record_from_document(child_run)
        decoded_child_receipt = receipt_record_from_document(child_execution).receipt
        self.assertEqual(
            decoded_child_receipt,
            decoded_child.receipt,
            "StoreReply run JSON and execution_receipts BSON must retain one exact Receipt",
        )
        self.assertEqual(0, decoded_child_receipt.meta.created_at.microsecond % 1_000)
        self.assertEqual(2, self.database["runs"].count_documents(scope))
        self.assertEqual(2, self.database["action_commands"].count_documents(scope))
        self.assertEqual(
            2,
            self.database["execution_receipts"].count_documents(scope),
        )
        mutations = list(self.database["action_mutations"].find(scope))
        expected_mutation = (
            "subject_role_grant" if expected_action == "request_bonus" else "operator_handoff"
        )
        self.assertEqual(2, len(mutations))
        self.assertEqual(
            {expected_mutation, "store_reply"},
            {item["mutation_kind"] for item in mutations},
            "the business action and delivery must each mutate exactly once",
        )
        delivery_mutation = next(
            item for item in mutations if item["mutation_kind"] == "store_reply"
        )
        self.assertEqual(
            decoded_child_receipt.meta.created_at,
            delivery_mutation["committed_at"],
        )
        outbound = list(
            self.database["messages"].find(
                {**scope, "conversation_id": conversation_id, "direction": "outbound"}
            )
        )
        self.assertEqual(1, len(outbound))
        self.assertEqual(decoded_child_receipt.meta.created_at, outbound[0]["created_at"])
        self.assertIn("зарегистрирован", outbound[0]["text"])

        detail = MongoRunInspectionRepository(
            cast(Any, self.database),
            tenant_id=self.tenant_id,
        ).get_conversation(conversation_id=conversation_id)
        self.assertIsNotNone(detail)
        assert detail is not None
        parent = next(item for item in detail.runs if item.run_id == run_id)
        self.assertEqual("delivered", parent.delivery.status)
        self.assertEqual(decoded_child_receipt.receipt_id, parent.delivery.receipt_id)
        self.assertEqual(outbound[0]["message_id"], parent.delivery.message_id)


if __name__ == "__main__":
    unittest.main()
