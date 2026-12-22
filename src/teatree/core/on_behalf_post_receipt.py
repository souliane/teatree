"""After-receipt notifier for colleague-visible on-behalf posts.

The companion of the *pre*-gate :mod:`teatree.core.on_behalf_gate_recorded`
(which decides whether a post may publish). This module fires *after* a
colleague-visible post has already published successfully — it DMs the
user the destination, a clickable artifact link, and a one-line summary
so every post made in their name, or by the factory bot while their voice is
held, is visible to them. The receipt opens with who acted.

Distinct concern from the pre-gate (kept in its own module so the
pre-gate stays pure): the pre-gate may BLOCK; this never can — the post
already happened, the caller already published. So the failure model is
**record-and-proceed**: attempt the notify, durably record its outcome
via :func:`teatree.core.notify.notify_user` (which never raises into the
caller and writes a ``BotPing`` FAILED/NOOP + ``OutboundClaim`` row on
non-delivery so the audit scanner re-DMs on drift), then return. Never
raise, never fail or roll back the post — a colleague comment cannot be
un-posted.

The receipt runs after every colleague-visible on-behalf post.

Delivery (the overlay's receipt log, else the owner DM) lives in
:mod:`teatree.core.owner_dm.receipt_delivery`, reached at call time.
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from teatree.core.egress_transport import egress_suppressed
from teatree.utils.slack_links import SlackMessage

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)

type ReceiptActor = Literal["owner", "bot"]

_OPENINGS: dict[ReceiptActor, str] = {
    "owner": "Posted under your identity to",
    "bot": "Posted by the factory bot to",
}


@dataclass(frozen=True, slots=True)
class PublishedPost:
    """What a colleague-visible post published and where.

    ``target``/``action``/``artifact_url`` form the idempotency key
    ``on_behalf_post:{target}:{action}:{artifact_url}`` — one DM per
    PUBLICATION, not per (target, action): a retry re-posts the same
    artifact and dedups, while a second comment on the same MR is a second
    publication and gets its own receipt.
    ``destination`` is the human-readable place the post landed (a review
    channel, an ``org/repo!7`` ref). ``artifact_url`` is the clickable
    permalink/URL of the post; ``notify_user``'s ``maybe_linkify``
    converts the ``[label](url)`` form to Slack ``<url|label>``. A
    non-URL ``artifact_url`` (a raw Slack channel id, or an internal
    note/discussion/line id) carries NO clickable link — the receipt
    names the destination plainly rather than emitting a dead
    ``[id](id)`` link that both breaks and leaks the internal id.
    ``summary`` is the one-line description of what was posted.
    ``message`` is the Slack message posted or reacted on; ``None`` when the post is not a Slack message.
    """

    target: str
    action: str
    destination: str
    artifact_url: str
    summary: str
    message: SlackMessage | None = None


def landed_message(messaging: "MessagingBackend", *, channel: str, ts: str, thread_ts: str = "") -> SlackMessage:
    """The Slack message at (*channel*, *ts*), carrying the permalink Slack answers for it when it answers."""
    try:
        permalink = messaging.get_permalink(channel=channel, ts=ts) if ts and not egress_suppressed() else ""
    except Exception:
        logger.warning("no permalink for %s/%s; the receipt links the archive form", channel, ts, exc_info=True)
        permalink = ""
    return SlackMessage(channel, ts, thread_ts, permalink)


def receipt_actor(route: dict[str, bool]) -> ReceiptActor:
    """The identity a colleague-surface wire call used, read from the route it was sent with."""
    return "bot" if route.get("as_bot") else "owner"


def notify_user_on_behalf_post(*, post: PublishedPost, actor: ReceiptActor) -> None:
    """DM the user that a colleague-visible *post* published, naming who acted.

    ``actor`` is the identity the wire call really used: ``"owner"`` (the
    user's own token) or ``"bot"`` (the factory bot). It is required so a
    caller cannot claim the owner's voice for a post the bot made.

    Every on-behalf publication sends this after-receipt visibility DM.

    Never raises into the caller and never fails or rolls back the post:
    ``notify_user`` already wraps every transport failure into a
    NOOP/FAILED ``BotPing`` row (the audit scanner re-DMs on drift), so
    a misconfigured Slack backend cannot break a legitimate publish.
    """
    from teatree.core.owner_dm.receipt_delivery import deliver_receipt

    artifact_url = post.artifact_url
    if artifact_url.startswith("http"):
        short = artifact_url.rsplit("/", 1)[-1] or artifact_url
        link_line = f"[{short}]({artifact_url})\n"
    else:
        link_line = ""
    text = f"{_OPENINGS[actor]} {post.destination}.\n{link_line}{post.summary}"
    deliver_receipt(
        key=f"on_behalf_post:{post.target}:{post.action}:{artifact_url}",
        text=text,
        artifact_url=artifact_url,
        message=post.message,
    )
