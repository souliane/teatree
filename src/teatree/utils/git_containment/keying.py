"""Where run pods write the checkouts and where the account keeps its own state, stdlib only."""

import os
from collections.abc import Mapping
from pathlib import Path

#: Where run pods write the checkouts, and where they mount it when the setting is unset.
CWD_ROOT_SETTING = "FACTORY_AGENT_WORKSPACES_ROOT"
DEFAULT_CWD_ROOT = "/home/factory/workspace"
#: The account's own state folder under its home, which no run writes: quarantine records and repository copies.
STATE_PARTS = (".local", "state", "teatree")


def checkouts_root(env: Mapping[str, str] | None = None) -> Path:
    """Where runs write the checkouts."""
    return Path((os.environ if env is None else env).get(CWD_ROOT_SETTING, DEFAULT_CWD_ROOT))


def within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)
