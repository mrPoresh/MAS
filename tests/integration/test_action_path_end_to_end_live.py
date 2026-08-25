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
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Lock
from typing import Any
from uuid import uuid4

from bson import Decimal128
from intent_platform.application.default_action_policies import default_action_scenario
from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    ModelUsageMetadata,
    StructuredModelResponse,
)
from intent_platform.application.outbox import (
    OutboxTickDisposition,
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
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioAdminRole,
)
from intent_platform.storage.identity import UserRecord, user_document_payload
from intent_platform.storage.ingress_models import (
    InboundPersistRequest,
    TrustedIdentityPin,
)
from intent_platform.storage.mongo_ingress import MongoIngressRepository
from intent_platform.storage.mongo_scenarios import MongoScenarioVersionRepository
from intent_platform.worker.action_path import (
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


def _intent_response(intent_id: str) -> StructuredModelResponse:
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
            self.database,
            self.client,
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

    def test_operator_request_reaches_one_truthful_outbound_reply(self) -> None:
        self._drive_action(
            message_text="Соедините меня с оператором",
            intent_id="human_operator",
            conversation_key="operator-end-to-end",
            expected_action="mark_operator_required",
        )

    def _drive_action(
        self,
        *,
        message_text: str,
        intent_id: str,
        conversation_key: str,
        expected_action: str,
    ) -> None:
        received_at = datetime.now(UTC).replace(microsecond=0)
        self._seed_subject(received_at)
        self._seed_action_scenario(received_at)

        ingress = MongoIngressRepository(
            self.database,
            client=self.client,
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
        outbox = build_outbox_worker(
            database=self.database,
            shared_client=self.client,
            tenant_id=self.tenant_id,
            worker_id="e2e-outbox",
            lease_duration=timedelta(seconds=60),
            retry_delay=timedelta(seconds=5),
        )
        dispatched_at = decision_at + timedelta(seconds=1)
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
        outbound = list(
            self.database["messages"].find(
                {**scope, "conversation_id": conversation_id, "direction": "outbound"}
            )
        )
        self.assertEqual(1, len(outbound))
        self.assertIn("зарегистрирован", outbound[0]["text"])


if __name__ == "__main__":
    unittest.main()
