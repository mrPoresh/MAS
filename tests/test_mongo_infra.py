from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "infra" / "mongo" / "index-manifest.json"


class MongoInfrastructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    def test_baseline_collections_are_declared(self) -> None:
        expected = {
            "users",
            "promotions",
            "bonuses",
            "conversations",
            "messages",
            "conversation_bindings",
            "ingress_receipts",
            "assembly_events",
            "turn_candidates",
            "turn_snapshots",
            "payouts",
            "document_statuses",
            "runs",
            "run_budgets",
            "action_commands",
            "action_mutations",
            "execution_receipts",
            "scenario_versions",
            "scenario_assignments",
            "scenario_lifecycle_receipts",
            "admin_config_mutation_receipts",
            "worker_runtime_states",
            "idempotency_records",
        }
        self.assertEqual(set(self.manifest), expected)

    def test_persist_first_ingress_indexes_enforce_tenant_scoped_deduplication(self) -> None:
        receipts = {
            spec["options"]["name"]: spec
            for spec in self.manifest["ingress_receipts"]
        }
        self.assertEqual(
            {"tenant_id": 1, "source": 1, "source_event_id": 1},
            receipts["uq_ingress_tenant_source_event"]["key"],
        )
        self.assertEqual(
            {"tenant_id": 1, "idempotency_key": 1},
            receipts["uq_ingress_tenant_idempotency"]["key"],
        )
        self.assertTrue(receipts["uq_ingress_tenant_source_event"]["options"]["unique"])
        self.assertTrue(receipts["uq_ingress_tenant_idempotency"]["options"]["unique"])
        self.assertEqual(
            {"tenant_id": 1, "receipt_id": 1},
            receipts["uq_ingress_tenant_receipt"]["key"],
        )

        assembly_due = next(
            spec
            for spec in self.manifest["assembly_events"]
            if spec["options"]["name"] == "ix_assembly_events_tenant_due_lease"
        )
        self.assertEqual(
            {"tenant_id": 1, "status": 1, "due_at": 1, "lease_until": 1},
            assembly_due["key"],
        )
        candidate_open = next(
            spec
            for spec in self.manifest["turn_candidates"]
            if spec["options"]["name"]
            == "uq_turn_candidates_tenant_open_conversation"
        )
        self.assertEqual(
            {"candidate.status": "open", "snapshot_id": None},
            candidate_open["options"]["partialFilterExpression"],
        )

    def test_outbox_dispatch_and_receipt_indexes_support_at_least_once(self) -> None:
        commands = {
            spec["options"]["name"]: spec for spec in self.manifest["action_commands"]
        }
        receipts = {
            spec["options"]["name"]: spec for spec in self.manifest["execution_receipts"]
        }
        mutations = {
            spec["options"]["name"]: spec for spec in self.manifest["action_mutations"]
        }
        # A stable command id plus a unique idempotency key is what makes
        # redelivery safe rather than duplicating a mutation.
        self.assertTrue(commands["uq_commands_tenant_command_id"]["options"]["unique"])
        self.assertTrue(commands["uq_commands_tenant_idempotency"]["options"]["unique"])
        self.assertEqual(
            {"tenant_id": 1, "status": 1, "available_at": 1, "lease_until": 1},
            commands["ix_commands_tenant_dispatch_lease"]["key"],
        )
        self.assertTrue(receipts["uq_receipts_tenant_idempotency"]["options"]["unique"])
        self.assertTrue(
            mutations["uq_action_mutations_tenant_idempotency"]["options"]["unique"]
        )
        self.assertEqual(
            {"tenant_id": 1, "idempotency_key": 1},
            receipts["uq_receipts_tenant_idempotency"]["key"],
        )

    def test_run_launch_indexes_bind_one_run_to_one_sealed_turn(self) -> None:
        snapshots = {
            spec["options"]["name"]: spec for spec in self.manifest["turn_snapshots"]
        }
        runs = {spec["options"]["name"]: spec for spec in self.manifest["runs"]}
        # A dead-lettered turn stays "never launched" forever, so it sits at the
        # front of the due range. Indexing the stamp keeps the claim from walking
        # past every retired turn on its way to the next real one.
        self.assertEqual(
            {
                "tenant_id": 1,
                "run_id": 1,
                "dead_lettered_at": 1,
                "available_at": 1,
                "lease_until": 1,
            },
            snapshots["ix_turn_snapshots_tenant_launch_queue"]["key"],
        )
        self.assertNotIn("ix_turn_snapshots_tenant_launch_lease", snapshots)
        # One run per sealed turn is what stops a redelivered turn from forking.
        self.assertTrue(runs["uq_runs_tenant_turn_id"]["options"]["unique"])
        self.assertEqual(
            {"tenant_id": 1, "turn_id": 1},
            runs["uq_runs_tenant_turn_id"]["key"],
        )

    def test_bootstrap_retires_indexes_whose_key_changed(self) -> None:
        bootstrap = (ROOT / "infra" / "mongo" / "bootstrap-indexes.js").read_text(
            encoding="utf-8"
        )
        declared = {
            spec["options"]["name"]
            for specs in self.manifest.values()
            for spec in specs
        }
        # createIndex refuses to redefine a name, so a renamed index has to be
        # dropped first - and the name it is dropped under must be gone from the
        # manifest, or bootstrap would drop what it just created.
        self.assertIn("ix_turn_snapshots_tenant_launch_lease", bootstrap)
        self.assertIn("ix_conversations_tenant_user_updated", bootstrap)
        self.assertIn("dropIndex", bootstrap)
        self.assertNotIn("ix_turn_snapshots_tenant_launch_lease", declared)
        self.assertNotIn("ix_conversations_tenant_user_updated", declared)

    def test_unique_indexes_are_tenant_scoped(self) -> None:
        for collection, specs in self.manifest.items():
            unique_specs = [spec for spec in specs if spec["options"].get("unique")]
            self.assertTrue(unique_specs, collection)
            for spec in unique_specs:
                self.assertEqual(next(iter(spec["key"])), "tenant_id", spec["options"]["name"])

    def test_index_names_are_unique_within_collection(self) -> None:
        for collection, specs in self.manifest.items():
            names = [spec["options"]["name"] for spec in specs]
            self.assertEqual(len(names), len(set(names)), collection)

    def test_compose_uses_mongo_8_replica_set_and_persistent_volume(self) -> None:
        compose = (ROOT / "infra" / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("image: mongo:8.0", compose)
        self.assertIn("--replSet", compose)
        self.assertIn("mongo-data:/data/db", compose)
        self.assertIn("healthcheck:", compose)
        self.assertIn('"127.0.0.1:${MAS_MONGO_PORT:-27018}:27017"', compose)

    def test_idempotency_ttl_and_tenant_identity_indexes_exist(self) -> None:
        specs = self.manifest["idempotency_records"]
        by_name = {spec["options"]["name"]: spec for spec in specs}
        identity = by_name["uq_idempotency_tenant_key"]
        expiry = by_name["ttl_idempotency_expiry"]
        self.assertEqual(list(identity["key"]), ["tenant_id", "idempotency_key"])
        self.assertEqual(expiry["key"], {"expires_at": 1})
        self.assertEqual(expiry["options"]["expireAfterSeconds"], 0)

    def test_worker_operations_indexes_cover_bounded_history_and_heartbeat(self) -> None:
        worker = {
            spec["options"]["name"]: spec
            for spec in self.manifest["worker_runtime_states"]
        }
        self.assertEqual(
            {"tenant_id": 1, "worker_id": 1, "instance_id": 1},
            worker["uq_worker_runtime_tenant_worker_instance"]["key"],
        )
        self.assertTrue(
            worker["uq_worker_runtime_tenant_worker_instance"]["options"]["unique"]
        )
        self.assertEqual(
            {"tenant_id": 1, "updated_at": -1, "worker_id": 1, "instance_id": 1},
            worker["ix_worker_runtime_tenant_updated"]["key"],
        )
        self.assertEqual(
            0,
            worker["ttl_worker_runtime_expiry"]["options"]["expireAfterSeconds"],
        )

        expected = {
            "assembly_events": "ix_assembly_events_tenant_created",
            "turn_snapshots": "ix_turn_snapshots_tenant_closed",
            "runs": "ix_runs_tenant_created",
            "action_commands": "ix_commands_tenant_status_updated",
            "execution_receipts": "ix_receipts_tenant_created",
        }
        for collection, name in expected.items():
            with self.subTest(collection=collection):
                names = {spec["options"]["name"] for spec in self.manifest[collection]}
                self.assertIn(name, names)

    def test_business_indexes_match_the_persisted_contracts(self) -> None:
        conversation_indexes = {
            spec["options"]["name"]: spec["key"]
            for spec in self.manifest["conversations"]
        }
        self.assertEqual(
            conversation_indexes["ix_conversations_tenant_updated_order"],
            {"tenant_id": 1, "updated_at": -1, "conversation_id": -1},
        )
        self.assertEqual(
            conversation_indexes["ix_conversations_tenant_user_updated_order"],
            {
                "tenant_id": 1,
                "user_id": 1,
                "updated_at": -1,
                "conversation_id": -1,
            },
        )
        self.assertEqual(
            conversation_indexes["ix_conversations_tenant_user_id_order"],
            {"tenant_id": 1, "user_id": 1, "conversation_id": 1},
        )
        self.assertEqual(
            conversation_indexes["ix_conversations_tenant_operator_updated_order"],
            {
                "tenant_id": 1,
                "requires_operator": 1,
                "updated_at": -1,
                "conversation_id": -1,
            },
        )
        self.assertEqual(
            conversation_indexes["ix_conversations_tenant_operator_id_order"],
            {"tenant_id": 1, "requires_operator": 1, "conversation_id": 1},
        )
        self.assertEqual(
            conversation_indexes["ix_conversations_tenant_language_updated_order"],
            {
                "tenant_id": 1,
                "preferred_language": 1,
                "updated_at": -1,
                "conversation_id": -1,
            },
        )
        self.assertEqual(
            conversation_indexes["ix_conversations_tenant_language_id_order"],
            {"tenant_id": 1, "preferred_language": 1, "conversation_id": 1},
        )

        promotion_indexes = {
            spec["options"]["name"]: spec["key"]
            for spec in self.manifest["promotions"]
        }
        self.assertEqual(
            promotion_indexes["ix_promotions_tenant_enabled_language_window"],
            {
                "tenant_id": 1,
                "enabled": 1,
                "presentations.language": 1,
                "active_from": 1,
                "active_until": 1,
            },
        )
        self.assertEqual(
            promotion_indexes["ix_promotions_tenant_enabled_country"],
            {"tenant_id": 1, "enabled": 1, "eligible_countries": 1},
        )

        bonus_indexes = {
            spec["options"]["name"]: spec["key"] for spec in self.manifest["bonuses"]
        }
        self.assertEqual(
            bonus_indexes["uq_bonuses_tenant_bonus_id"],
            {"tenant_id": 1, "bonus_id": 1},
        )
        self.assertEqual(
            bonus_indexes["ix_bonuses_tenant_active_country"],
            {"tenant_id": 1, "active": 1, "country": 1},
        )
        self.assertEqual(
            bonus_indexes["ix_bonuses_tenant_required_roles"],
            {"tenant_id": 1, "required_roles": 1},
        )

        payout_indexes = {
            spec["options"]["name"]: spec["key"]
            for spec in self.manifest["payouts"]
        }
        self.assertEqual(
            payout_indexes["ix_payouts_tenant_user_requested"],
            {"tenant_id": 1, "user_id": 1, "requested_at": -1},
        )

    def test_runtime_smoke_commits_a_replica_set_transaction(self) -> None:
        smoke = (ROOT / "infra" / "mongo" / "smoke.js").read_text(encoding="utf-8")
        self.assertIn("startSession", smoke)
        self.assertIn("startTransaction", smoke)
        self.assertIn("commitTransaction", smoke)
        self.assertIn('transaction: "committed"', smoke)

    def test_replica_initialization_uses_direct_admin_commands(self) -> None:
        init_script = (ROOT / "infra" / "mongo" / "init-replica-set.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("replSetInitiate", init_script)
        self.assertIn("replSetGetConfig", init_script)
        self.assertNotIn("rs.initiate(", init_script)

    def test_receipt_command_lookup_allows_reconciliation_history(self) -> None:
        receipt_indexes = {
            spec["options"]["name"]: spec
            for spec in self.manifest["execution_receipts"]
        }
        command_lookup = receipt_indexes["ix_receipts_tenant_command_id"]
        self.assertEqual(
            {"tenant_id": 1, "command_id": 1},
            command_lookup["key"],
        )
        self.assertNotIn("unique", command_lookup["options"])

    def test_scenario_indexes_enforce_tenant_versions_assignments_and_receipts(self) -> None:
        versions = {
            spec["options"]["name"]: spec
            for spec in self.manifest["scenario_versions"]
        }
        assignments = {
            spec["options"]["name"]: spec
            for spec in self.manifest["scenario_assignments"]
        }
        receipts = {
            spec["options"]["name"]: spec
            for spec in self.manifest["scenario_lifecycle_receipts"]
        }
        self.assertEqual(
            {"tenant_id": 1, "lane": 1, "scenario_key": 1},
            versions["uq_scenario_versions_tenant_key"]["key"],
        )
        self.assertTrue(
            versions["uq_scenario_versions_tenant_key"]["options"]["unique"]
        )
        self.assertEqual(
            {"tenant_id": 1, "assignment_key": 1},
            assignments["uq_scenario_assignments_tenant_key"]["key"],
        )
        self.assertTrue(
            assignments["uq_scenario_assignments_tenant_key"]["options"]["unique"]
        )
        self.assertEqual(
            {"tenant_id": 1, "lane": 1, "idempotency_key": 1},
            receipts["uq_scenario_lifecycle_tenant_idempotency"]["key"],
        )
        self.assertTrue(
            receipts["uq_scenario_lifecycle_tenant_idempotency"]["options"][
                "unique"
            ]
        )

    def test_admin_config_ledger_is_tenant_resource_and_idempotency_scoped(self) -> None:
        indexes = {
            spec["options"]["name"]: spec
            for spec in self.manifest["admin_config_mutation_receipts"]
        }
        identity = indexes["uq_admin_config_tenant_resource_idempotency"]
        self.assertEqual(
            {"tenant_id": 1, "resource_kind": 1, "idempotency_key": 1},
            identity["key"],
        )
        self.assertTrue(identity["options"]["unique"])
        self.assertEqual(
            {
                "tenant_id": 1,
                "resource_kind": 1,
                "target_resource_id": 1,
                "completed_at": -1,
            },
            indexes["ix_admin_config_tenant_resource_target_completed"]["key"],
        )


if __name__ == "__main__":
    unittest.main()
