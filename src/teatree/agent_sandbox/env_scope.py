"""The environment an agent run starts from: deny-by-default by name, so a factory secret never rides along."""

import os
from collections.abc import Mapping
from pathlib import Path

from teatree.agents.coordinator_shell import SHELL_READING_NAMES
from teatree.config.control_database import URL_SETTING
from teatree.config.run_snapshot import RUN_CONTEXT_SETTING
from teatree.core.e2e_scenario import E2E_APP_ENV, E2E_TENANT_ENV
from teatree.core.push.factory_commit_identity import identity_env
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV

TASK_ENV_SETTING = "FACTORY_AGENT_TASK_ENV"
RUNS_DIR_SETTING = "FACTORY_AGENT_RUNS_DIR"
DEFAULT_RUNS_DIR = "/run/factory-agent-runs"
HOOK_MIRRORS_DIRECTORY = "hook-mirrors"
HOOK_REDIRECTS_FILE = "redirects.gitconfig"
E2E_LOGIN_SETTING = "FACTORY_AGENT_E2E_LOGIN"
#: The variable the e2e specs read the shared test login from.
E2E_LOGIN_ENV = "E2E_LOGIN_PASSWORD"
E2E_TENANT_SETTING = "FACTORY_AGENT_E2E_TENANT"
#: The entries of the logins a run was not handed, by name and never by value.
NOT_HANDED_SETTING = "FACTORY_AGENT_LOGINS_NOT_HANDED"
#: What a run is told about itself; the hooks in its pod know a factory run by the marker its spawn carries.
RUN_NAMES = frozenset(
    {
        RUN_CONTEXT_SETTING,
        NOT_HANDED_SETTING,
        DISPATCHED_AGENT_ENV,
        "FACTORY_AGENT_RUN_TOKEN",
        "FACTORY_AGENT_BRIDGE_DIR",
    }
)

BASELINE_NAMES = frozenset(
    {
        "CLAUDE_AGENT_SDK_VERSION",
        "CLAUDE_CODE_ENTRYPOINT",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PYTEST_XDIST_AUTO_NUM_WORKERS",
        "TERM",
        "TZ",
    }
)
ANTHROPIC_ACCOUNT_NAMES = frozenset({"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"})
MODEL_CREDENTIAL_NAMES = ANTHROPIC_ACCOUNT_NAMES | {"OPENAI_API_KEY"}
ALWAYS_ALLOWED = BASELINE_NAMES | MODEL_CREDENTIAL_NAMES | RUN_NAMES
NEVER_DECLARABLE_PREFIXES = (
    "FACTORY_GITLAB_",
    "FACTORY_IMAGE_REF",
    "FACTORY_LOGS_",
    "FACTORY_MASTER",
    "FACTORY_SECRET_",
    "T3_ADMIN",
    "T3_SECRET",
    URL_SETTING,
)


def hook_mirror_root(env: Mapping[str, str] = os.environ) -> Path:
    return Path(env.get(RUNS_DIR_SETTING, DEFAULT_RUNS_DIR)) / HOOK_MIRRORS_DIRECTORY


class TaskEnvDeclarationError(ValueError):
    pass


def declared_task_names(source: Mapping[str, str]) -> frozenset[str]:
    names = frozenset(name.strip() for name in source.get(TASK_ENV_SETTING, "").split(",") if name.strip())
    for name in sorted(names):
        if name.startswith(NEVER_DECLARABLE_PREFIXES):
            msg = f"a task cannot declare {name}: it names the factory's key, secret store or control database"
            raise TaskEnvDeclarationError(msg)
        if name in SHELL_READING_NAMES:
            msg = f"a task cannot declare {name}: the shell screen reads a cd to a bare name as ./name"
            raise TaskEnvDeclarationError(msg)
    return names


def scoped_env(source: Mapping[str, str]) -> dict[str, str]:
    allowed = ALWAYS_ALLOWED | declared_task_names(source)
    env = {name: value for name, value in source.items() if name in allowed}
    if E2E_LOGIN_SETTING in source:
        env[E2E_LOGIN_ENV] = source[E2E_LOGIN_SETTING]
    if E2E_TENANT_SETTING in source:
        tenant, app = (*source[E2E_TENANT_SETTING].split(), "", "")[:2]
        env.update({E2E_TENANT_ENV: tenant, E2E_APP_ENV: app})
    return {**env, **identity_env()}
