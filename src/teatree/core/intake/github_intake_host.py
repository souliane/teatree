"""The GitHub host intake lists with when no bot token is mounted: the login the identity ladder picks to read."""

import logging
from typing import TYPE_CHECKING

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_host_factory import ladder_github_host
from teatree.core.intake.queue_order import project_board
from teatree.core.overlay_repos import owned_repo_slugs
from teatree.utils.forge import FORGE_HOSTS

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)


def intake_github_host(overlay: "OverlayBase | None") -> CodeHostBackend | None:
    """With no bot token, a GitHub overlay lists its intake with the login the identity ladder picks to read.

    Asked once per intake tick, never per host build: the pick records a grant. In personal mode it is the person's own.
    """
    if overlay is None or overlay.config.code_host != "github" or overlay.config.get_github_token():
        return None
    if not (slugs := owned_repo_slugs(overlay)):
        logger.warning("GitHub intake names no repository to pick a reading login for")
        return None
    host = ladder_github_host(
        f"https://{FORGE_HOSTS['github']}/{slugs[0]}", "read", board=project_board(overlay.config)
    )
    if host is None:
        logger.warning("GitHub intake: the identity ladder picked no login to read %s", slugs[0])
    return host
