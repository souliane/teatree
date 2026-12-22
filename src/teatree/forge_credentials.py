"""Import-safe forge credential resolution seam.

Forge consumers live at several architecture layers, while the owning-overlay
lookup and DB-backed pass-key route live in :mod:`teatree.core`.  This module
keeps the dependency pointing down: consumers call one state-preserving seam,
and the overlay loader registers the core-side provider once it is available.
Before registration the seam fails closed. It never consults ambient forge
credentials.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from teatree.utils.forge import PUSH_TOKEN_ENV

FORGE_TOKEN_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN")
#: What git's credential helper for a forge reads the routed token from; GitHub's helper reads its push token.
GIT_TOKEN_ENV = {"gitlab": "GITLAB_TOKEN", "github": PUSH_TOKEN_ENV["github"]}
_MIN_ACTIVE_TOKEN_LENGTH = 8


def forge_token_env(forge: str, token: str) -> dict[str, str]:
    """The env that hands a routed *token* for *forge* to git's credential helper."""
    return {GIT_TOKEN_ENV[forge]: token} if token and forge in GIT_TOKEN_ENV else {}


def with_forge_token(env: Mapping[str, str], forge: str, token: str) -> dict[str, str]:
    """*env* without any push token it inherited, plus *forge*'s routed one, so no other forge's token rides along."""
    inherited = {key: value for key, value in env.items() if key not in PUSH_TOKEN_ENV.values()}
    return inherited | forge_token_env(forge, token)


def scrub_active_tokens(text: str, env: Mapping[str, str]) -> str:
    for key in FORGE_TOKEN_ENV_KEYS:
        value = env.get(key, "")
        if len(value) >= _MIN_ACTIVE_TOKEN_LENGTH:
            text = text.replace(value, "<redacted>")
    return text


class ForgeTokenState(StrEnum):
    TOKEN = "token"  # noqa: S105 - state name, not a credential
    UNSET = "unset"
    UNREADABLE = "unreadable"


class ForgeCredentialTarget(StrEnum):
    OVERLAY = "overlay"
    NAMED_OVERLAY = "named-overlay"
    REPO = "repo"
    URL = "url"
    SLUG = "slug"


@dataclass(frozen=True, slots=True)
class ForgeTokenResolution:
    credential: str
    overlay_name: str
    state: ForgeTokenState
    token: str = ""
    pass_key: str = ""
    route_source: str = "unset"
    detail: str = ""

    @property
    def setting(self) -> str:
        return f"{self.credential}_pass_key"


@dataclass(frozen=True, slots=True)
class ForgeCredentialRequest:
    target_kind: ForgeCredentialTarget
    target: Any
    credential: str
    overlay_name: str = ""
    forge: str = ""


ForgeCredentialProvider = Callable[[ForgeCredentialRequest], ForgeTokenResolution]


def _unregistered_provider(request: ForgeCredentialRequest) -> ForgeTokenResolution:
    return ForgeTokenResolution(
        request.credential,
        request.overlay_name,
        ForgeTokenState.UNSET,
        detail="forge credential provider is not registered",
    )


_provider: ForgeCredentialProvider = _unregistered_provider


def register_forge_credential_provider(provider: ForgeCredentialProvider) -> None:
    """Install the core-side owning-overlay resolver."""
    global _provider  # noqa: PLW0603 - the single inverted-dependency registration seam
    _provider = provider


def resolve_overlay_token(
    overlay: object,
    *,
    credential: str,
    overlay_name: str = "",
) -> ForgeTokenResolution:
    return _provider(
        ForgeCredentialRequest(
            ForgeCredentialTarget.OVERLAY,
            overlay,
            credential,
            overlay_name=overlay_name,
        )
    )


def resolve_named_overlay_token(overlay_name: str, *, credential: str) -> ForgeTokenResolution:
    return _provider(
        ForgeCredentialRequest(
            ForgeCredentialTarget.NAMED_OVERLAY,
            overlay_name,
            credential,
            overlay_name=overlay_name,
        )
    )


def resolve_repo_token(repo: str, *, credential: str) -> ForgeTokenResolution:
    return _provider(ForgeCredentialRequest(ForgeCredentialTarget.REPO, repo, credential))


def resolve_url_token(url: str, *, credential: str) -> ForgeTokenResolution:
    return _provider(ForgeCredentialRequest(ForgeCredentialTarget.URL, url, credential))


def resolve_slug_token(slug: str, *, forge: str, credential: str) -> ForgeTokenResolution:
    return _provider(
        ForgeCredentialRequest(
            ForgeCredentialTarget.SLUG,
            slug,
            credential,
            forge=forge,
        )
    )


__all__ = [
    "FORGE_TOKEN_ENV_KEYS",
    "ForgeCredentialRequest",
    "ForgeCredentialTarget",
    "ForgeTokenResolution",
    "ForgeTokenState",
    "forge_token_env",
    "register_forge_credential_provider",
    "resolve_named_overlay_token",
    "resolve_overlay_token",
    "resolve_repo_token",
    "resolve_slug_token",
    "resolve_url_token",
    "scrub_active_tokens",
    "with_forge_token",
]
