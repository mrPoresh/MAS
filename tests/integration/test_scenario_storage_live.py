from __future__ import annotations

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any
from uuid import uuid4

from intent_platform.application.default_action_policies import default_action_scenario
from intent_platform.application.default_read_only_scenario import default_scenario
from intent_platform.application.scenario_lifecycle import (
    ScenarioLifecycleApplicationService,
)
from intent_platform.application.scenario_versions import (
    ACTION_RUNTIME_ASSIGNMENT,
    READ_RUNTIME_ASSIGNMENT,
    ScenarioStoreScopeMismatch,
    immutable_scenario_definition,
)
from intent_platform.domain.base import VersionedRef, fingerprint_text
from intent_platform.domain.enums import ReceiptStatus
from intent_platform.domain.scenario_lifecycle import (
    ScenarioAdminPrincipal,
    ScenarioAdminRole,
)
from intent_platform.domain.scenarios import ScenarioDefinition
from intent_platform.storage.mongo_scenarios import MongoScenarioVersionRepository
from intent_platform.storage.scenario_codec import scenario_lifecycle_from_document
from intent_platform.storage.scenario_seed import seed_default_scenarios
from pymongo import MongoClient

LIVE_TEST_ENV = "MAS_RUN_LIVE_MONGO_TESTS"
DEFAULT_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
COLLECTIONS = (
    "scenario_versions",
    "scenario_assignments",
    "scenario_lifecycle_receipts",
)


@unittest.skipUnless(
    os.environ.get(LIVE_TEST_ENV) == "1",
    f"set {LIVE_TEST_ENV}=1 to run against the local replica set",
)
class LiveScenarioStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.uri = os.environ.get("MAS_MONGO_URI", DEFAULT_URI)
        self.database_name = os.environ.get("MAS_MONGO_DATABASE", "intent_platform")
        suffix = uuid4().hex
        self.tenant_a = f"live-scenario-a-{suffix}"
        self.tenant_b = f"live-scenario-b-{suffix}"
        self.client: MongoClient[dict[str, Any]] = self._client()
        self.database = self.client[self.database_name]
        self.addCleanup(self._cleanup)

    def _client(self) -> MongoClient[dict[str, Any]]:
        return MongoClient(
            self.uri,
            tz_aware=True,
            serverSelectionTimeoutMS=2_000,
        )

    def _cleanup(self) -> None:
        for collection in COLLECTIONS:
            self.database[collection].delete_many(
                {"tenant_id": {"$in": [self.tenant_a, self.tenant_b]}}
            )
        self.client.close()

    def _repository(
        self,
        tenant_id: str,
        *,
        assignment_key: str = READ_RUNTIME_ASSIGNMENT,
    ) -> MongoScenarioVersionRepository:
        return MongoScenarioVersionRepository(
            self.database,
            self.client,
            tenant_id=tenant_id,
            assignment_key=assignment_key,
        )

    def _principal(self, tenant_id: str) -> ScenarioAdminPrincipal:
        return ScenarioAdminPrincipal(
            tenant_id=tenant_id,
            actor_id="live-scenario-owner",
            role=ScenarioAdminRole.OWNER,
            authenticator_ref=VersionedRef(
                kind="authenticator",
                definition_id="live-scenario",
                version="1.0.0",
                fingerprint=fingerprint_text("authenticator:live-scenario:1.0.0"),
            ),
            authenticated_at=datetime.now(UTC),
        )

    def _activate(self, tenant_id: str) -> ScenarioDefinition:
        repository = self._repository(tenant_id)
        service = ScenarioLifecycleApplicationService(
            store_factory=lambda requested: repository
        )
        principal = self._principal(tenant_id)
        definition = immutable_scenario_definition(default_scenario(tenant_id))
        now = datetime.now(UTC)
        created = service.create_draft(
            principal=principal,
            definition=definition,
            idempotency_key="live-create",
            now=now,
        )
        published = service.publish(
            principal=principal,
            scenario_ref=definition.scenario_ref,
            expected_revision=created.after_revision,
            idempotency_key="live-publish",
            now=now,
        )
        activated = service.activate(
            principal=principal,
            scenario_ref=definition.scenario_ref,
            expected_revision=published.after_revision,
            idempotency_key="live-activate",
            now=now,
        )
        self.assertEqual(ReceiptStatus.COMPLETED, activated.status)
        return definition

    def test_active_version_survives_client_restart_and_never_crosses_tenant(self) -> None:
        definition = self._activate(self.tenant_a)
        self.client.close()
        self.client = self._client()
        self.database = self.client[self.database_name]

        restarted = self._repository(self.tenant_a)
        self.assertIsNotNone(
            restarted.get_pinned(
                tenant_id=self.tenant_a,
                scenario_ref=definition.scenario_ref,
            )
        )
        other_tenant = self._repository(self.tenant_b)
        self.assertIsNone(
            other_tenant.get_pinned(
                tenant_id=self.tenant_b,
                scenario_ref=definition.scenario_ref,
            )
        )
        with self.assertRaises(ScenarioStoreScopeMismatch):
            restarted.get_pinned(
                tenant_id=self.tenant_b,
                scenario_ref=definition.scenario_ref,
            )

        self.assertEqual(
            1,
            self.database["scenario_versions"].count_documents(
                {"tenant_id": self.tenant_a}
            ),
        )
        self.assertEqual(
            3,
            self.database["scenario_lifecycle_receipts"].count_documents(
                {"tenant_id": self.tenant_a}
            ),
        )
        lifecycle = tuple(
            scenario_lifecycle_from_document(document)
            for document in self.database["scenario_lifecycle_receipts"].find(
                {"tenant_id": self.tenant_a}
            )
        )
        activation = next(
            record
            for record in lifecycle
            if record.execution.command.operation.value == "activate"
        )
        stored = restarted.get_version(definition.scenario_ref)
        assert stored is not None
        self.assertEqual(stored.canonical_fingerprint(), activation.receipt.result_fingerprint)

    def test_code_owned_lane_seed_replays_exactly_without_duplicate_state(self) -> None:
        first = seed_default_scenarios(
            self.database,
            self.client,
            tenant_ids=(self.tenant_a,),
            model_name="gpt-5.6-luna",
        )
        second = seed_default_scenarios(
            self.database,
            self.client,
            tenant_ids=(self.tenant_a,),
            model_name="gpt-5.6-luna",
        )

        self.assertEqual(first, second)
        self.assertEqual(
            2,
            self.database["scenario_versions"].count_documents(
                {"tenant_id": self.tenant_a}
            ),
        )
        self.assertEqual(
            6,
            self.database["scenario_lifecycle_receipts"].count_documents(
                {"tenant_id": self.tenant_a}
            ),
        )
        for assignment_key in (READ_RUNTIME_ASSIGNMENT, ACTION_RUNTIME_ASSIGNMENT):
            repository = MongoScenarioVersionRepository(
                self.database,
                self.client,
                tenant_id=self.tenant_a,
                assignment_key=assignment_key,
            )
            self.assertIsNotNone(repository.get_active_definition())

    def test_code_owned_lower_ref_upgrade_activates_with_a_clock_behind_active(self) -> None:
        initial_at = datetime.now(UTC)
        seed_default_scenarios(
            self.database,
            self.client,
            tenant_ids=(self.tenant_a,),
            model_name="z-model",
            clock=lambda: initial_at,
        )
        previous: dict[str, datetime] = {}
        for assignment_key in (READ_RUNTIME_ASSIGNMENT, ACTION_RUNTIME_ASSIGNMENT):
            repository = self._repository(self.tenant_a, assignment_key=assignment_key)
            assignment = repository.get_active_assignment()
            assert assignment is not None and assignment.scenario_ref is not None
            record = repository.get_version(assignment.scenario_ref)
            assert record is not None
            previous[assignment_key] = record.created_at

        seed_default_scenarios(
            self.database,
            self.client,
            tenant_ids=(self.tenant_a,),
            model_name="gpt-5.6-luna",
            clock=lambda: initial_at - timedelta(days=1),
        )

        expected = {
            READ_RUNTIME_ASSIGNMENT: default_scenario(
                self.tenant_a,
                model_name="gpt-5.6-luna",
            ).scenario_ref,
            ACTION_RUNTIME_ASSIGNMENT: default_action_scenario(
                self.tenant_a,
                model_name="gpt-5.6-luna",
            ).scenario_ref,
        }
        for assignment_key, expected_ref in expected.items():
            repository = self._repository(self.tenant_a, assignment_key=assignment_key)
            assignment = repository.get_active_assignment()
            assert assignment is not None and assignment.scenario_ref is not None
            self.assertEqual(expected_ref, assignment.scenario_ref)
            record = repository.get_version(expected_ref)
            assert record is not None
            self.assertGreater(record.created_at, previous[assignment_key])

    def test_concurrent_same_key_has_one_state_change_and_one_exact_receipt(self) -> None:
        principal = self._principal(self.tenant_a)
        definition = immutable_scenario_definition(default_scenario(self.tenant_a))
        base = datetime.now(UTC)
        barrier = Barrier(2)

        def create(offset: int):
            repository = self._repository(self.tenant_a)
            service = ScenarioLifecycleApplicationService(
                store_factory=lambda requested: repository
            )
            barrier.wait(timeout=5)
            return service.create_draft(
                principal=principal,
                definition=definition,
                idempotency_key="concurrent-create",
                now=base + timedelta(milliseconds=offset),
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            receipts = tuple(executor.map(create, (0, 100)))

        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(ReceiptStatus.COMPLETED, receipts[0].status)
        self.assertEqual(
            1,
            self.database["scenario_versions"].count_documents(
                {"tenant_id": self.tenant_a, "lane": READ_RUNTIME_ASSIGNMENT}
            ),
        )
        self.assertEqual(
            1,
            self.database["scenario_lifecycle_receipts"].count_documents(
                {
                    "tenant_id": self.tenant_a,
                    "lane": READ_RUNTIME_ASSIGNMENT,
                    "idempotency_key": "concurrent-create",
                }
            ),
        )


if __name__ == "__main__":
    unittest.main()
