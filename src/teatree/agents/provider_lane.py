"""Whether a dispatch on a metered provider would get a key, asked before the route moves a run onto it."""

from teatree.config import AgentHarnessProvider, get_effective_settings
from teatree.credential_config import api_key_lane_available
from teatree.llm.credentials import CredentialError
from teatree.llm.openai_compatible import OpenAICompatibleCredential, resolve_openai_compatible_backend


def lane_available(provider: str, *, scope: str) -> bool:
    if AgentHarnessProvider.parse(provider) is not AgentHarnessProvider.OPENAI_COMPATIBLE:
        return api_key_lane_available(scope=scope)
    settings = get_effective_settings(scope or None)
    entry = settings.openai_compatible_credential_entry or None
    try:
        resolve_openai_compatible_backend(
            base_url=settings.openai_compatible_base_url,
            model="",
            credential=OpenAICompatibleCredential(pass_path_override=entry),
        )
    except CredentialError:
        return False
    return True
