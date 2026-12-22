"""A Slack reply's text: bare ``!N`` / ``#N`` references made links by the active overlay's resolvers."""

from teatree.core import overlay_loader
from teatree.slack_mrkdwn import slack_linkify


def linkify_for_slack(body: str) -> str:
    """Rewrite bare references to Slack mrkdwn links; any resolver or overlay failure leaves the plain linkify.

    An unresolvable reference is left bare for the bare-reference gate to handle, and a post never crashes on it.
    """
    if not body:
        return body
    try:
        overlay = overlay_loader.get_overlay()
    except Exception:  # noqa: BLE001 — overlay resolution is best-effort; never crash a post
        return slack_linkify(body)
    return slack_linkify(body, mr_resolver=overlay.resolve_mr_token, issue_resolver=overlay.resolve_issue_token)
