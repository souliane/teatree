"""The logins this factory's own forge tokens authenticate as, derived at worker boot for the hooks to read.

The worker stores the host-keyed map in the ``derived_forge_identities`` internal-state row, which the cold hooks read.
"""

import logging
from urllib.parse import urlparse

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.backend_registry import get_backend_provider
from teatree.core.models import ConfigSetting
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_all_overlays
from teatree.hooks.foreign_mr_cli import DERIVED_IDENTITIES_KEY

logger = logging.getLogger(__name__)

GITHUB_HOST = "github.com"


class NoForgeIdentityError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("no configured forge token named its own login")


def forge_host_name(host: CodeHostBackend, overlay: OverlayBase) -> str:
    return GITHUB_HOST if host.forge == "github" else urlparse(overlay.config.gitlab_url).hostname or ""


def derive_forge_identities() -> dict[str, list[str]]:
    """Host name to the logins its configured tokens authenticate as; a token that cannot name itself adds none."""
    identities: dict[str, list[str]] = {}
    for overlay in get_all_overlays().values():
        for host in get_backend_provider().get_code_hosts(overlay):
            try:
                login = host.current_user().strip()
            except Exception:
                logger.warning("current_user() failed on a code host; its login is not derived", exc_info=True)
                continue
            hostname = forge_host_name(host, overlay)
            if hostname and login and login not in identities.setdefault(hostname, []):
                identities[hostname].append(login)
    return {hostname: logins for hostname, logins in identities.items() if logins}


def settle_forge_identities() -> str:
    """Store the derived map and say what it holds; raises when no token named its login, leaving the stored map."""
    derived = derive_forge_identities()
    if not derived:
        raise NoForgeIdentityError
    ConfigSetting.objects.set_value(DERIVED_IDENTITIES_KEY, derived)
    return f"{DERIVED_IDENTITIES_KEY} stored: " + ", ".join(
        f"{host}={logins}" for host, logins in sorted(derived.items())
    )
