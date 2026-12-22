"""An eval run's model child in an agent slot: scratch on the shared volume, a held seat, its env and its limits."""

import os
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from claude_agent_sdk import ClaudeAgentOptions

from teatree.agent_sandbox.client import DEFAULT_WAIT_SECONDS
from teatree.agent_sandbox.dispatch import (
    HOLD_OWNER,
    LIFETIME_MARGIN_SECONDS,
    SandboxRefusalError,
    SlotSeats,
    sandboxed_options,
)
from teatree.agent_sandbox.env_scope import TASK_ENV_SETTING
from teatree.agent_sandbox.runner import CWD_ROOT_SETTING, DEFAULT_CWD_ROOT
from teatree.config import AgentHarnessProvider
from teatree.config.setting_registries import AGENT_HARNESS_PROVIDER_ENV
from teatree.deploy_roles import in_control_plane
from teatree.eval.credential import METERED_EVAL_PROVIDERS
from teatree.eval.resource_caps import METERED_DEFAULT_BUDGET_USD
from teatree.llm.credentials import AnthropicApiKeyCredential, AnthropicSubscriptionCredential
from teatree.utils.env import environ

SHARED_SCRATCH = ("t3-workspaces", ".t3-eval")
REDIRECTED_HOME = ("HOME", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR")
SEAT_OWNER_PREFIX = f"{HOLD_OWNER}eval-"


def scratch_root() -> Path | None:
    if not in_control_plane():
        return None
    root = Path(os.environ.get(CWD_ROOT_SETTING, DEFAULT_CWD_ROOT)).joinpath(*SHARED_SCRATCH)
    root.mkdir(parents=True, exist_ok=True)
    return root


def pinned_credential(credential: str | None) -> str | None:
    return credential or (AgentHarnessProvider.SUBSCRIPTION_OAUTH.value if in_control_plane() else None)


def refuse_scenario(features: Sequence[str]) -> None:
    if in_control_plane() and features:
        msg = (
            f"an eval scenario that uses {', '.join(features)} needs files only the worker can see; "
            "an agent slot runs only scenarios without them"
        )
        raise SandboxRefusalError(msg)


def slot_options(options: ClaudeAgentOptions) -> ClaudeAgentOptions:
    if not in_control_plane():
        return options
    cap = options.max_budget_usd
    if cap is None or cap > METERED_DEFAULT_BUDGET_USD:
        msg = f"an eval cap of {cap} USD is above the {METERED_DEFAULT_BUDGET_USD:g} USD an agent slot may spend on one"
        raise SandboxRefusalError(msg)
    scratch = scratch_root()
    if scratch is None or options.cwd is None or not Path(options.cwd).resolve().is_relative_to(scratch.resolve()):
        msg = f"an eval run in an agent slot works under {scratch}, not under {options.cwd}"
        raise SandboxRefusalError(msg)
    # Built inside the run's event loop, where settings cannot be read; the eval CLI pins this env tier.
    provider = os.environ.get(AGENT_HARNESS_PROVIDER_ENV)
    metered = AgentHarnessProvider.parse(provider) in METERED_EVAL_PROVIDERS if provider else False
    credential = AnthropicApiKeyCredential() if metered else AnthropicSubscriptionCredential()
    blanked = credential.spec.conflicting_vars
    env = {**options.env, **dict.fromkeys(blanked, ""), TASK_ENV_SETTING: ",".join(REDIRECTED_HOME)}
    # The SDK starts its child with this process's environment under the options' env.
    if not {**environ(), **env}.get(credential.spec.env_var):
        what = "the metered API key named by --credential api_key" if metered else "the subscription OAuth token"
        msg = f"an eval run in an agent slot rides {what}, and {credential.spec.env_var} is not set"
        raise SandboxRefusalError(msg)
    return sandboxed_options(replace(options, env=env))


@contextmanager
def seat(run_seconds: float) -> Generator[None]:
    lease_seconds = int(run_seconds + LIFETIME_MARGIN_SECONDS)
    owner = f"{SEAT_OWNER_PREFIX}{uuid4().hex}"
    with SlotSeats.held(owner, lease_seconds=lease_seconds, wait_seconds=DEFAULT_WAIT_SECONDS):
        yield
