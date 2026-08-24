from __future__ import annotations

import copy
import unittest
from typing import Any, cast

from intent_platform.application.audit_replay import (
    AuditReplayApplicationService,
    AuditReplayMissing,
)
from intent_platform.application.run_inspection import RunInspectionApplicationService
from intent_platform.domain.enums import RunStatus
from intent_platform.storage.mongo_inspection import MongoRunInspectionRepository

from tests.unit.test_audit_replay import RAW_INPUT, RAW_RESPONSE, _inspection
from tests.unit.test_mongo_inspection import _seeded

TENANT = "tenant-a"


class AuditReplayStorageIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.database = _seeded(with_action=True)
        recorded = _inspection(run_id="run-1")
        assert recorded.audit is not None
        self.database["runs"].documents[0]["audit"] = recorded.audit.model_dump(
            mode="python"
        )
        # The generic inspection seed stops at VERIFIED even when its optional
        # outbox and receipt collections are populated. Replay needs one
        # coherent settled chain, so this integration fixture records the
        # completed durable fence attested by that completed receipt.
        self.database["runs"].documents[0]["fence"]["status"] = (
            RunStatus.COMPLETED.value
        )
        inspection = RunInspectionApplicationService(
            repository_factory=lambda tenant_id: MongoRunInspectionRepository(
                cast(Any, self.database),
                tenant_id=tenant_id,
            )
        )
        self.service = AuditReplayApplicationService(inspection_service=inspection)

    def test_mongo_projection_replays_and_compares_without_any_write(self) -> None:
        before = {
            name: copy.deepcopy(collection.documents)
            for name, collection in self.database.collections.items()
        }

        replay = self.service.replay(tenant_id=TENANT, run_id="run-1")
        comparison = self.service.compare(
            tenant_id=TENANT,
            baseline_run_id="run-1",
            candidate_run_id="run-1",
        )

        after = {
            name: collection.documents
            for name, collection in self.database.collections.items()
        }
        self.assertEqual(before, after)
        self.assertTrue(replay.read_only)
        self.assertTrue(comparison.read_only)
        self.assertTrue(comparison.equivalent)
        self.assertNotIn(RAW_INPUT, replay.model_dump_json())
        self.assertNotIn(RAW_RESPONSE, replay.model_dump_json())

        # The adapter reads only the immutable run/audit, command, and receipt
        # collections. Business conversation data is not consulted by replay.
        for name in ("conversations", "messages"):
            self.assertEqual(0, self.database[name].find_one_calls)
            self.assertEqual(0, self.database[name].find_calls)
        self.assertGreater(self.database["runs"].find_one_calls, 0)
        self.assertGreater(self.database["action_commands"].find_calls, 0)
        self.assertGreater(self.database["execution_receipts"].find_calls, 0)

    def test_tenant_filter_makes_another_tenants_record_absent(self) -> None:
        with self.assertRaises(AuditReplayMissing):
            self.service.replay(tenant_id="tenant-b", run_id="run-1")


if __name__ == "__main__":
    unittest.main()
