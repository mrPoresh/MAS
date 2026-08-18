from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from intent_platform.api.settings import AppSettings
from intent_platform.worker.settings import WorkerSettings

_SETTINGS_CLASSES = (AppSettings, WorkerSettings)
_ENV_PREFIX = "MAS_"


@pytest.fixture(autouse=True, scope="session")
def isolate_settings_from_the_local_environment() -> Iterator[None]:
    """Keep the developer's own configuration out of every test in the suite.

    Both settings classes name ``.env`` in their model config, and
    pydantic-settings consults that file during validation - including through
    ``model_validate``. A suite that reads it does not test the code, it tests
    the machine: enabling a flag locally silently flipped six assertions about
    the action path being off, and a test could equally pass here and fail on a
    colleague's laptop for reasons neither of them can see.

    Real ``MAS_*`` variables are cleared for the same reason. A test that wants
    a setting states it; a test that wants to prove the file is read passes an
    explicit path of its own.
    """

    removed = {
        name: value
        for name, value in os.environ.items()
        if name.upper().startswith(_ENV_PREFIX)
    }
    for name in removed:
        del os.environ[name]

    original = [(cls, cls.model_config.get("env_file")) for cls in _SETTINGS_CLASSES]
    for settings_class in _SETTINGS_CLASSES:
        settings_class.model_config["env_file"] = None
    try:
        yield
    finally:
        for settings_class, env_file in original:
            settings_class.model_config["env_file"] = env_file
        os.environ.update(removed)
