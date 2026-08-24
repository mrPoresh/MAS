from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

_ENV_PREFIX = "MAS_"


@pytest.fixture(autouse=True, scope="session")
def isolate_settings_from_the_local_environment() -> Iterator[None]:
    """Keep the developer's own configuration out of every test in the suite.

    Settings constructors do not discover dotenv files, but process-level
    ``MAS_*`` values remain a valid production source. The suite removes those
    values so a developer's shell cannot silently flip an assertion. A test
    that wants a setting states it; a test that wants to prove an explicit file
    is read passes a temporary path of its own.
    """

    removed = {
        name: value
        for name, value in os.environ.items()
        if name.upper().startswith(_ENV_PREFIX)
    }
    for name in removed:
        del os.environ[name]

    try:
        yield
    finally:
        os.environ.update(removed)
