"""Text and the configured recipient for review requests and re-requests."""

from teatree.core.overlay_loader import get_all_overlays
from teatree.utils.slack_links import is_slack_user_id

ANOTHER_LOOK = "could you please have another look?"


def request_recipient(overlay: str) -> str:
    instance = get_all_overlays().get(overlay) if overlay else None
    mention = getattr(instance.config, "review_request_mention", "") if instance else ""
    if mention.startswith("<@") and mention.endswith(">") and is_slack_user_id(mention[2:-1]):
        return mention[2:-1]
    return ""


def request_prefix(overlay: str) -> str:
    recipient = request_recipient(overlay)
    return f"<@{recipient}> " if recipient else ""


def render_review_request(*parts: str, overlay: str) -> str:
    prefix = request_prefix(overlay)
    body = " ".join(part for part in parts if part)
    return prefix + body.removeprefix(prefix)
