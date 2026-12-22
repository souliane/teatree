"""The live owner-authorship check shared by review-request commands."""

import logging

from teatree.config import get_effective_settings
from teatree.core.forge_host_factory import code_host_serving
from teatree.core.overlay_loader import infer_overlay_for_url
from teatree.core.review.review_candidate import is_self_authored

logger = logging.getLogger(__name__)


def owner_authorship(mr_url: str, overlay_name: str | None = None) -> bool | None:
    """Read authorship from the forge selected for this request."""
    try:
        if overlay_name is None:
            overlay_name = infer_overlay_for_url(mr_url)
        host = code_host_serving(mr_url, overlay_name)
        identities = tuple(get_effective_settings(overlay_name or None).user_identity_aliases)
    except Exception:
        logger.exception("Could not resolve review-request owner identity for %s", mr_url)
        return None
    return is_self_authored(mr_url, host, identities)
