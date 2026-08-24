"""Drive one message through every tick that stands between it and a mutation.

Each tick is covered on its own elsewhere, with fakes on both sides. That is
what let a fully built, fully tested executor sit in the worker unreachable
because no intent named it. This test asks the only question those cannot: does
a real message, persisted by the real ingress boundary, actually come out the
far end as a changed role and a receipt.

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
from typing import Any
from uuid import uuid4

from bson import Decimal128
from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    ModelUsageMetadata,
    StructuredModelResponse,
)
from intent_platform.application.run_launch_worker import RunLaunchTickDisposition
from intent_platform.application.turn_worker import (
    TurnAssemblyTickDisposition,
    TurnAssemblyWorker,
)
from intent_platform.storage.identity import UserRecord, user_document_payload
from intent_platform.storage.ingress_models import (
    InboundPersistRequest,
    TrustedIdentityPin,
)
from intent_platform.storage.mongo_ingress import MongoIngressRepository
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
    "execution_receipts",
)


def _bonus_request_response() -> StructuredModelResponse:
    """The only inference in the chain, pinned so the rest stays deterministic."""

    return StructuredModelResponse(
        output_json=json.dumps(
            {
                "language": "ru",
                "semantic_status": "complete",
                "intents": [
                    {
                        "intent_id": "bonus_request",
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

    def test_a_message_becomes_a_role_change_and_a_receipt(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        self._seed_subject(now)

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
                conversation_key="end-to-end",
                identity=TrustedIdentityPin.from_trusted_email(
                    user_id=USER_ID,
                    email=EMAIL,
                ),
                source_language="ru",
                message_text="Хочу получить бонус",
                received_at=now,
                idempotency_key=f"idempotency-{uuid4().hex}",
            )
        )

        # Tick 1: the quiet window has to have passed, so the turn is assembled
        # against a clock that is already beyond it rather than by sleeping.
        sealed_at = now + timedelta(seconds=10)
        assembly = TurnAssemblyWorker(ingress, worker_id="e2e-assembly")
        self.assertEqual(
            TurnAssemblyTickDisposition.EVENT_APPLIED,
            assembly.process_once(sealed_at).disposition,
        )
        self.assertEqual(
            TurnAssemblyTickDisposition.TURN_COMPLETED,
            assembly.process_once(sealed_at).disposition,
        )

        # Tick 2: understanding, verification, policy, commit and the outbox row.
        launch = build_run_launch_worker(
            database=self.database,
            shared_client=self.client,
            gateway=DeterministicFakeModelGateway((_bonus_request_response(),)),
            tenant_id=self.tenant_id,
            worker_id="e2e-launch",
            model_name="gpt-5.6-luna",
            lease_duration=timedelta(seconds=60),
            retry_delay=timedelta(seconds=5),
        )
        launched = launch.process_once(sealed_at)
        self.assertEqual(RunLaunchTickDisposition.RUN_COMPLETED, launched.disposition)
        self.assertIsNotNone(launched.run_id)

        # Tick 3: the command is leased, executed and receipted.
        outbox = build_outbox_worker(
            database=self.database,
            shared_client=self.client,
            tenant_id=self.tenant_id,
            worker_id="e2e-outbox",
            lease_duration=timedelta(seconds=60),
            retry_delay=timedelta(seconds=5),
        )
        outbox.process_once(sealed_at)

        self._assert_the_chain_completed(receipt.conversation_id, launched.run_id)

    def _assert_the_chain_completed(
        self,
        conversation_id: str,
        run_id: str | None,
    ) -> None:
        scope = {"tenant_id": self.tenant_id}

        run = self.database["runs"].find_one({**scope, "run_id": run_id})
        self.assertIsNotNone(run, "the run recorded nothing; its ledger may share a collection")
        assert run is not None
        context = run.get("context")
        assert isinstance(context, dict)

        command = self.database["action_commands"].find_one({**scope, "run_id": run_id})
        self.assertIsNotNone(command, "no command was enqueued for an approved bonus request")
        assert command is not None
        self.assertEqual("completed", command["status"])

        execution = self.database["execution_receipts"].find_one({**scope, "run_id": run_id})
        self.assertIsNotNone(execution, "the command completed without leaving a receipt")

        user = self.database["users"].find_one({**scope, "user_id": USER_ID})
        assert user is not None
        self.assertIn("bonus_req", user["roles"])
        self.assertEqual(2, user["revision"], "a mutation must move the subject revision")

        conversation = self.database["conversations"].find_one(
            {**scope, "conversation_id": conversation_id}
        )
        assert conversation is not None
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


if __name__ == "__main__":
    unittest.main()
