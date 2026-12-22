"""What the deployment fixes for the privileged git, none of it taken from the process that calls it."""

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple

from teatree.deploy_roles import ROLE_SETTING
from teatree.hooks.push_proof import account_home
from teatree.utils.forge import GITLAB_API_URL

if TYPE_CHECKING:
    from teatree.config.repos_row import RowRead

DEFAULT_REAL_GIT = "/usr/bin/git"
CONTAINER_INIT_ENVIRONMENT = Path("/proc/1/environ")
# what the factory's credential helper reads to find the store; none of them names a program
HELPER_SETTINGS = frozenset(
    {
        ROLE_SETTING,
        "FACTORY_SECRET_PROJECT",
        "FACTORY_SECRET_DIR",
        "DJANGO_SETTINGS_MODULE",
        # on a venue without /.dockerenv the role alone tells the helper it may read the stack's control DB
        ROLE_SETTING,
    }
)
CREDENTIAL_SUBCOMMANDS = frozenset(
    {"archive", "clone", "credential", "fetch", "ls-remote", "pull", "push", "remote", "submodule"}
)


class DeploymentUnreadableError(RuntimeError):
    pass


def _read_declarations(env: Mapping[str, str]) -> "RowRead":
    from teatree.agent_sandbox.declared_repos_read import read_declarations

    return read_declarations(env)


class GuardDeployment(NamedTuple):
    home: Path
    real_git: str = DEFAULT_REAL_GIT
    helper_settings: Mapping[str, str] = MappingProxyType({})
    forge_api: str = GITLAB_API_URL
    unreadable: str = ""
    declarations: "Callable[[Mapping[str, str]], RowRead]" = _read_declarations

    def warning(self, subcommand: str) -> str:
        """Empty unless *subcommand* may ask for a credential: elsewhere a caller reads stderr as git failing."""
        if not self.unreadable or subcommand not in CREDENTIAL_SUBCOMMANDS:
            return ""
        return f"git: warning: {self.unreadable}\n"


def container_helper_settings(source: Path | None = None) -> dict[str, str]:
    source = source or CONTAINER_INIT_ENVIRONMENT
    try:
        records = source.read_bytes().split(b"\0")
    except OSError as exc:
        msg = f"the container's own environment ({source}) cannot be read, so the helper's settings are unknown"
        raise DeploymentUnreadableError(msg) from exc
    pairs = (os.fsdecode(record).partition("=") for record in records if record)
    return {name: value for name, _equals, value in pairs if name in HELPER_SETTINGS}


def from_the_account() -> GuardDeployment:
    home = account_home()
    try:
        return GuardDeployment(home=home, helper_settings=container_helper_settings())
    except DeploymentUnreadableError as exc:
        return GuardDeployment(home=home, unreadable=str(exc))
