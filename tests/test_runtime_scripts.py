from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RuntimeScriptTests(unittest.TestCase):
    def test_api_script_binds_to_loopback_and_uses_the_runtime_factory(self) -> None:
        script = (ROOT / "scripts" / "run-api.ps1").read_text(encoding="utf-8")

        self.assertIn('[string]$BindHost = "127.0.0.1"', script)
        self.assertIn("intent_platform.api.runtime:create_runtime_app", script)
        self.assertIn("--factory", script)
        self.assertIn("--env-file $EnvironmentFile", script)
        self.assertIn('Join-Path $RepositoryRoot ".env"', script)

    def test_worker_script_runs_the_standalone_runtime_and_supports_one_tick(self) -> None:
        script = (ROOT / "scripts" / "run-worker.ps1").read_text(encoding="utf-8")

        self.assertIn("intent_platform.worker.runtime", script)
        self.assertIn('[switch]$Once', script)
        self.assertIn('$Arguments += "--once"', script)
        self.assertIn('"--env-file"', script)
        self.assertIn('$EnvironmentFile', script)

    def test_example_environment_has_no_real_secret_and_explicit_tenants(self) -> None:
        example = (ROOT / ".env.example").read_text(encoding="utf-8")

        self.assertIn(
            "MAS_LOCAL_INGRESS_TOKEN=replace-with-a-random-token-of-at-least-32-characters",
            example,
        )
        self.assertIn("MAS_LOCAL_ADMIN_TESTER_TOKEN=\n", example)
        self.assertIn(
            "MAS_LOCAL_ADMIN_OWNER_TOKEN="
            "replace-with-a-distinct-random-owner-token-of-at-least-32-characters",
            example,
        )
        self.assertIn("MAS_TENANTS=tenant-a,tenant-b", example)
        self.assertIn("MAS_WORKER_TENANTS=tenant-a,tenant-b", example)
        self.assertIn("MAS_OPENAI_API_KEY=\n", example)

    def test_scenario_migration_precedes_scenario_seed(self) -> None:
        seed_script = (ROOT / "scripts" / "mongo-seed.ps1").read_text(
            encoding="utf-8"
        )
        migration_script = (
            ROOT / "scripts" / "mongo-migrate-scenarios.ps1"
        ).read_text(encoding="utf-8")
        migration_module = "intent_platform.storage.migrate_scenario_storage"
        seed_module = "intent_platform.storage.scenario_seed"

        self.assertIn(migration_module, migration_script)
        self.assertIn(migration_module, seed_script)
        self.assertIn(seed_module, seed_script)
        self.assertLess(seed_script.index(migration_module), seed_script.index(seed_module))


if __name__ == "__main__":
    unittest.main()
