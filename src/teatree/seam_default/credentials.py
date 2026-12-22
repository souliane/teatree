"""Bound credential routing for the default overlay's consumers."""

import logging
from dataclasses import dataclass, field
from typing import Final

from teatree.config.credential_pass_key import PassKeyResolution, PassKeySource
from teatree.config.discovery import BUILT_IN_OVERLAY
from teatree.core.overlay import OverlayConfig
from teatree.forge_credentials import ForgeTokenResolution, resolve_named_overlay_token
from teatree.seam_default.registry_keys import DefaultRegistryKeys
from teatree.secret_store import pass_store
from teatree.utils.secrets import SecretStoreError

FACTORY_OVERLAY = BUILT_IN_OVERLAY.name
logger = logging.getLogger(__name__)


def factory_config() -> OverlayConfig:
    """The bound config: the default settings module read through the class declaring the keys its readers look up."""
    return DefaultRegistryKeys(settings_module="teatree.seam_default.overlay_settings", overlay_name=FACTORY_OVERLAY)


def _factory_pass_key_resolution(credential: str) -> PassKeyResolution:
    return factory_config().resolve_pass_key(credential)


def factory_pass_key(credential: str) -> str:
    """Return the venue's DB-resolved pass entry for a default-overlay credential."""
    return _factory_pass_key_resolution(credential).value


#: The overlay credential each forge's bot token is read through; the GitHub one is the code host's own token.
FACTORY_BOT_CREDENTIALS: Final = {"gitlab": "gitlab_factory_bot_token", "github": "github_token"}
APP_READ_ACCOUNT: Final = "factory GitHub App"
#: What the App's published token may do on its repositories: read, which the ladder compares as level 20.
APP_READ_LEVEL: Final = 20


@dataclass(frozen=True, slots=True)
class BotCredential:
    token: str = field(repr=False)
    account: str = "factory bot"
    #: The level its grant fixes on the repository; ``None`` when the forge is asked who holds it.
    level: int | None = None
    #: Proven unable to write anywhere: the App's published token, whose permissions are read only.
    reads_only: bool = False


def factory_bot_credential(forge: str = "gitlab", repo: str = "", *, reading: bool = False) -> BotCredential:
    """The factory bot's credential on *forge*: for a GitHub read, the App read token the forge writer published.

    Otherwise the bot token entry, resolved through the overlay's own route so a venue's alias row applies; empty
    when the venue stores none, which is how an instance with no service account runs on people's own tokens.
    """
    from teatree.backends.github.read_token import app_read_token

    if forge == "github" and reading and (published := app_read_token(repo)):
        return BotCredential(published, APP_READ_ACCOUNT, APP_READ_LEVEL, reads_only=True)
    return BotCredential(factory_bot_resolution(forge).token)


def factory_bot_resolution(forge: str = "gitlab") -> ForgeTokenResolution:
    """The bot entry read through the overlay's route, whose state tells an unreadable entry from one never stored."""
    return resolve_named_overlay_token(FACTORY_OVERLAY, credential=FACTORY_BOT_CREDENTIALS[forge])


def factory_bot_token() -> str:
    """The factory bot's GitLab token."""
    return factory_bot_credential().token


def read_factory_secret(credential: str) -> str:
    """Read one secret through its bound overlay/global/declared route."""
    resolution = _factory_pass_key_resolution(credential)
    if not resolution.value:
        logger.warning(
            "Example credential route %s resolved from %s with no pass entry; no secret was read",
            resolution.setting,
            resolution.source.value,
        )
        return ""
    return pass_store.pass_or_default(resolution.value)


def read_factory_secret_or_default(credential: str, default: str) -> str:
    """Read a routed secret, defaulting only when the route or entry is absent."""
    resolution = _factory_pass_key_resolution(credential)
    if resolution.source is PassKeySource.UNREADABLE:
        msg = f"{resolution.setting} resolved from {resolution.source.value}; refusing the local fallback"
        raise SecretStoreError(msg)
    if not resolution.value:
        return default
    return pass_store.pass_or_default(resolution.value, default)


def stored_gitlab_token() -> str:
    """The token the venue routes ``gitlab_token`` to; an unreadable route raises rather than reading as none stored."""
    return read_factory_secret_or_default("gitlab_token", "")
