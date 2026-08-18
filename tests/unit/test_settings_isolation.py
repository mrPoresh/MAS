from __future__ import annotations

import os
import unittest

from intent_platform.api.settings import AppSettings
from intent_platform.worker.settings import WorkerSettings
from pydantic import ValidationError


class SettingsIsolationTests(unittest.TestCase):
    """A suite that reads the developer's configuration tests the machine.

    Both settings classes name `.env` in their model config, and
    pydantic-settings consults it during validation - `model_validate`
    included. The session fixture in tests/conftest.py takes that away, and
    these assertions are what keeps it taken away.
    """

    def test_no_settings_class_reads_a_dotenv_file(self) -> None:
        for settings_class in (AppSettings, WorkerSettings):
            with self.subTest(settings=settings_class.__name__):
                self.assertIsNone(settings_class.model_config.get("env_file"))

    def test_no_platform_variable_survives_in_the_environment(self) -> None:
        leaked = sorted(
            name for name in os.environ if name.upper().startswith("MAS_")
        )

        self.assertEqual([], leaked)

    def test_settings_with_no_source_cannot_be_built(self) -> None:
        # The strongest evidence that nothing external supplies values: the
        # required fields have nowhere to come from, so construction fails.
        for settings_class in (AppSettings, WorkerSettings):
            with self.subTest(settings=settings_class.__name__), self.assertRaises(
                ValidationError
            ):
                settings_class()

    def test_a_test_that_wants_a_setting_still_states_it(self) -> None:
        settings = WorkerSettings(
            worker_tenants=("tenant-a",),
            worker_id="worker-1",
        )

        self.assertEqual(("tenant-a",), settings.worker_tenants)
        self.assertFalse(settings.worker_action_path_enabled)


if __name__ == "__main__":
    unittest.main()
