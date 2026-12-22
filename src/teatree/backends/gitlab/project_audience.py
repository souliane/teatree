"""The forge's answer to whether the instance's person alone sees a project, which lifts stealth for it."""

import logging

from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.backend_factory import code_host_from_overlay
from teatree.utils.url_slug import ProjectLocation

logger = logging.getLogger(__name__)


def seen_alone(project: str) -> bool:
    """Whether only the account the instance's token signs in as sees *project*; every doubt answers no, logged."""
    try:
        return not _shown_beyond(project)
    except Exception:
        logger.warning("Stealth stays on for %s: who sees it could not be read", project, exc_info=True)
        return False


def _shown_beyond(project: str) -> str:
    client = getattr(code_host_from_overlay(), "client", None)
    if not isinstance(client, GitLabAPI):
        return _logged(project, "the instance's code host is not a GitLab one")
    location, forge = ProjectLocation.of(project), ProjectLocation.of(client.base_url)
    if not location.path or (location.scheme and (location.host, location.port) != (forge.host, forge.port)):
        return _logged(project, f"it is not a project on {client.base_url}")
    if not (login := client.current_username()):
        return _logged(project, "the instance's forge token names no login")
    audience = client.project_audience(location.path)
    return _logged(project, audience.shown_beyond(login.casefold()), read_now=not audience.from_cache)


def _logged(project: str, reason: str, *, read_now: bool = False) -> str:
    """At INFO only when the forge was just asked, so a write repeated on a kept or unread answer adds no line."""
    if reason:
        logger.log(logging.INFO if read_now else logging.DEBUG, "Stealth stays on for %s: %s", project, reason)
    return reason
