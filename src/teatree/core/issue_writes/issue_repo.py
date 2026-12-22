import logging

from teatree.core.backend_protocols import CodeHostBackend
from teatree.utils.url_slug import project_slug_from_ref

logger = logging.getLogger(__name__)


def resolve_issue_repo(host: CodeHostBackend, issue_url: str) -> str:
    """The repo slug for *issue_url*, falling back to its parsed URL path.

    The slug feeds the leak gate and send-proxy allowlist. An unrecognised URL
    remains the destination, so the gate still scans it conservatively.
    """
    try:
        resolved = host.repo_for_issue_url(issue_url)
    except Exception:  # an unresolvable slug degrades the gate's lookup, never the scan
        logger.warning("issue-hygiene: could not resolve a repo slug for %s", issue_url, exc_info=True)
        resolved = ""
    return project_slug_from_ref(resolved) or project_slug_from_ref(issue_url) or resolved or issue_url
