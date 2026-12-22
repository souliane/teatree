"""An issue an admin answered never is closed as not planned, when the admin or the factory filed it."""

import logging

from teatree.core.backend_protocols import IssueClose, IssueCloseReason
from teatree.core.backend_registry import get_backend_provider
from teatree.core.issue_hygiene import IssueWriteConflictError, close_with_rationale
from teatree.core.overlay_loader import get_overlay
from teatree.core.send_proxy import OutboundBlockedError
from teatree.utils.url_slug import pr_ref_from_url
from teatree.visibility import not_planned_close

logger = logging.getLogger(__name__)


def close_issue_not_planned(url: str, *, overlay: str) -> str:
    """Close *url* as not planned when the admin or the factory filed it; a merge request is never closed.

    The outcome: ``closed``, ``external_refused`` for an issue somebody else filed, or empty when nothing was written.
    """
    if not url.startswith("https://") or pr_ref_from_url(url) is not None:
        return ""
    host = get_backend_provider().get_code_host_for_url(get_overlay(overlay or None), url)
    if host is None:
        return ""
    try:
        outcome = close_with_rationale(
            host=host,
            issue_url=url,
            close=IssueClose(
                not_planned_close(url),
                IssueCloseReason.NOT_PLANNED,
                "start_answered_never",
            ),
        )
    except (IssueWriteConflictError, OutboundBlockedError) as held:
        logger.warning("The issue %s answered never stays open: %s", url, held)
        return ""
    return outcome.kind
