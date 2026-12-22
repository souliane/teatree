from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from claude_agent_sdk import ClaudeAgentOptions

from teatree.agents.credential_policy import resolve_credential_provider
from teatree.agents.harness import Harness, HarnessSession, resolve_harness
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.config import AgentHarness, AgentHarnessProvider, get_effective_settings
from teatree.credential_config import resolve_api_key_credential, resolve_subscription_credential
from teatree.llm.credentials import reject_ambient_base_url_redirect
from teatree.utils.git_run import git_env_without_overrides

SCRUBBED_SPAWN_VARS = ("VIRTUAL_ENV",)


# Core's private system_child_env, restated because PLC2701 bars the import; a test pins the two together.
def dispatch_child_env(scope: str = "") -> dict[str, str] | None:
    provider = resolve_credential_provider(get_effective_settings(scope or None).agent_harness_provider, scope=scope)
    if provider not in AgentHarnessProvider.valid_for(AgentHarness.CLAUDE_SDK):
        reject_ambient_base_url_redirect()
        return None
    credential = (
        resolve_api_key_credential(scope=scope)
        if provider is AgentHarnessProvider.API_KEY
        else resolve_subscription_credential(scope=scope)
    )
    base = {key: value for key, value in git_env_without_overrides().items() if key not in SCRUBBED_SPAWN_VARS}
    return credential.child_env(base)


@dataclass(frozen=True, slots=True)
class CredentialedHarness:
    harness: Harness
    env: dict[str, str]

    @property
    def capabilities(self) -> HarnessCapabilities:
        return self.harness.capabilities

    def open(self, options: ClaudeAgentOptions) -> AbstractAsyncContextManager[HarnessSession]:
        options.env = {**(options.env or {}), **self.env}
        return self.harness.open(options)


def credentialed_harness(scope: str = "") -> Harness:
    harness = resolve_harness()
    env = dispatch_child_env(scope) if harness.capabilities.spawns_cli_child else None
    return CredentialedHarness(harness, env) if env else harness
