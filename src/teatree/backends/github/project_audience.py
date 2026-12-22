"""The forge's answer to whether the instance's person alone sees a GitHub repository, which lifts stealth for it."""

import logging

from teatree.backends.github.client import GitHubCodeHost
from teatree.core.forge_host_factory import code_host_serving
from teatree.utils.throttled_log import info_throttled
from teatree.utils.url_slug import ProjectLocation

logger = logging.getLogger(__name__)


def seen_alone(project: str) -> bool:
    """Whether only the account the instance's GitHub token signs in as sees *project*; every doubt answers no."""
    try:
        return not _shown_beyond(project)
    except Exception:
        logger.warning("Stealth stays on for %s: who sees it could not be read", project, exc_info=True)
        return False


def _shown_beyond(project: str) -> str:
    slug = "/".join(ProjectLocation.of(project).path.split("/")[:2])
    host = code_host_serving(slug)
    if not isinstance(host, GitHubCodeHost):
        return _logged(project, "the instance has no GitHub code host")
    if not (login := host.current_user()):
        return _logged(project, "the instance's GitHub token names no login")
    return _logged(project, host.repository_audience(slug).shown_beyond(login.casefold()))


def _logged(project: str, reason: str) -> str:
    if reason:
        info_throttled(logger, f"github-audience:{project}", "Stealth stays on for %s: %s", project, reason)
    return reason
