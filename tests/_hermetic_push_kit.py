"""What ``push_branch`` reads from the process, pinned for a test.

A push test that read whatever an earlier test left behind flapped for every merge request that moved the test-file
split: the overlay registry, the bot-identity store, git's global config, HOME and the ambient tokens are all shared
by every test in a worker.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from teatree.config.control_database import URL_SETTING
from teatree.core.overlay_loader import reset_overlay_cache
from teatree.deploy_roles import ROLE_SETTING
from teatree.utils.env import RUN_TASK_ENV
from tests._control_store import provision_control_store

PINNED_PREFIXES = ("T3_", "GIT_", "PRE_COMMIT_")
AMBIENT_VARIABLES = frozenset({"GITLAB_TOKEN", "GH_TOKEN", "GITLAB_URL", ROLE_SETTING, RUN_TASK_ENV})


@contextmanager
def hermetic_push_environment(directory: Path) -> Iterator[None]:
    """Run with git's global and system config empty, HOME in ``directory``, no ambient token, a pinned identity store.

    The overlay registry is rebuilt on entry and dropped on exit, so nothing a test before this one cached is read and
    nothing this one cached is left for the next.
    """
    with patch.dict(os.environ):
        for name in [name for name in os.environ if name.startswith(PINNED_PREFIXES) or name in AMBIENT_VARIABLES]:
            del os.environ[name]
        os.environ.update(
            {
                "HOME": str(directory),
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                URL_SETTING: provision_control_store().url,
            }
        )
        reset_overlay_cache()
        try:
            yield
        finally:
            reset_overlay_cache()
