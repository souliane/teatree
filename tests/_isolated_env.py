"""An environment a test may empty without falling back to the host's own home, config and control database."""

import os
from collections.abc import Mapping

from teatree.utils.disposable_checkout import DISPOSABLE_ROOTS_ENV

#: The keys the root conftest's ``isolated_test_process_env`` points at the test's own directories.
ISOLATION_KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "T3_CONTROL_DB_DIR", DISPOSABLE_ROOTS_ENV)


def isolated_environ(values: Mapping[str, str] | None = None) -> dict[str, str]:
    """Only the isolation keys of the current environment, plus *values*: what to clear ``os.environ`` down to."""
    return {key: os.environ[key] for key in ISOLATION_KEYS if key in os.environ} | dict(values or {})
