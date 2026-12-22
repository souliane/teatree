"""Slack reactions on ticket state transitions.

When a ticket transitions between FSM states, we want the corresponding
Slack review-request message to get an emoji reaction so reviewers can see
the state change at a glance (``:tada:`` on merge, ``:arrows_counterclockwise:``
on rework, …).  The review permalink stored on each PR entry gives us the
Slack ``channel`` and ``timestamp`` needed for ``reactions.add``.

``add_reaction`` sends through the one reaction wire function; :func:`add_reaction_verified`
wraps it with an immediate verify-by-reread — a fresh ``reactions.get`` call
confirms the emoji is actually visible before the caller trusts the write.
The FSM-facing entry point below (``add_reactions_for_transition``) goes
through the verified wrapper. It never posts the approval check: the broadcast
scanner places that one from the forge's approvals alone.
"""

import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

import httpx

from teatree.backends.slack import egress
from teatree.backends.slack.egress import ReactionTarget, SlackPayload
from teatree.backends.slack.endpoint import SLACK_API_URL, bearer_headers
from teatree.backends.slack.react_errors import SlackReactionError, build_react_error_message
from teatree.backends.slack.routing import OwnerDmOnlyError
from teatree.backends.slack.self_identity import resolve_own_identity
from teatree.core.overlay_loader import get_overlay
from teatree.slack_reactors import reacted_by
from teatree.types import APPROVAL_CHECK_EMOJI, RawAPIDict
from teatree.utils.url_slug import SlackPermalink

if TYPE_CHECKING:
    from teatree.core.models import Ticket

# An engagement reaction on the author's own announcement would read as a self-review.
_ENGAGEMENT_EMOJIS: frozenset[str] = frozenset({"eyes", "hand", "raised_hand"})

logger = logging.getLogger(__name__)


class _TransportFailedError(Exception):
    """Slack was not reached, or answered with no JSON; the text names the call."""


def _web_api(method: str, send: Callable[[], httpx.Response]) -> RawAPIDict:
    try:
        response = send()
    except httpx.HTTPError as exc:
        msg = f"{method} failed: {exc}"
        raise _TransportFailedError(msg) from exc
    if not response.is_success:
        msg = f"{method} HTTP {response.status_code}"
        raise _TransportFailedError(msg)
    try:
        return response.json()
    except (json.JSONDecodeError, ValueError) as exc:
        msg = f"{method} returned a non-JSON 2xx body: {exc}"
        raise _TransportFailedError(msg) from exc


def _post(method: str, payload: SlackPayload, *, token: str = "", idempotent: bool = True) -> RawAPIDict:
    del idempotent
    return _web_api(
        method,
        lambda: httpx.post(f"{SLACK_API_URL}/{method}", headers=bearer_headers(token), timeout=10.0, data=payload),
    )


def _read(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
    return _web_api(
        method,
        lambda: httpx.get(f"{SLACK_API_URL}/{method}", headers=bearer_headers(token), timeout=10.0, params=params),
    )


def add_reaction(token: str, channel_id: str, timestamp: str, emoji: str, *, reactor_id: str = "") -> bool:
    """Add *emoji* through the one reaction wire function; True when it is on the message.

    ``already_reacted`` — Slack's, or the wire function's when the message already says it — is success.
    A refused claim, an unreadable message for a mirror emoji, and a transport failure return ``False`` and are
    logged: a Slack outage must not block FSM transitions. Slack-API failures (``ok:false``) raise
    :class:`SlackReactionError`; FSM wrappers catch it so a Slack auth gap cannot block a transition.
    """
    if not (token and channel_id and timestamp and emoji):
        return False
    from teatree.core.publishing import reaction_claims

    target = ReactionTarget(channel=channel_id, ts=timestamp, token=token, own_ids=frozenset({reactor_id} - {""}))
    try:
        payload = egress.add_reaction(_post, _read, target=target, emoji=emoji)
    except reaction_claims.ReactionClaimRefusedError as refused:
        logger.warning("Slack reaction :%s: on %s/%s not sent: %s", emoji, channel_id, timestamp, refused.cause)
        return False
    except _TransportFailedError as failed:
        logger.warning("Slack %s", failed)
        return False
    error = str(payload.get("error") or "")
    if payload.get("ok") or error == "already_reacted":
        return True
    if error.startswith("reactions_unreadable"):
        logger.warning("Slack reaction :%s: on %s/%s not sent: %s", emoji, channel_id, timestamp, error)
        return False
    if payload.get("recorded_refusal"):
        return False
    raise SlackReactionError(error, build_react_error_message(error, channel_id, timestamp))


def _reread_reaction_present(token: str, channel_id: str, timestamp: str, emoji: str, reactor_id: str) -> bool:
    """Independent ``reactions.get`` read: True only when *reactor_id* itself holds *emoji*.

    Raises on a transport failure or a Slack ``ok:false`` so
    :func:`teatree.core.verify_by_reread.verify_by_reread` normalizes it to an
    ``not_confirmed`` outcome rather than a crash; the caller has already
    posted the reaction, so a broken reread must degrade, never raise.
    """
    response = httpx.get(
        f"{SLACK_API_URL}/reactions.get",
        headers=bearer_headers(token),
        params={"channel": channel_id, "timestamp": timestamp, "full": "true"},
        timeout=10.0,
    )
    response.raise_for_status()
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError) as exc:
        msg = f"Slack reactions.get returned a non-JSON 2xx body for {channel_id}/{timestamp}: {exc}"
        raise RuntimeError(msg) from exc
    if not payload.get("ok"):
        msg = f"Slack reactions.get error={payload.get('error', '')!r} for {channel_id}/{timestamp}"
        raise RuntimeError(msg)
    return reacted_by(payload.get("message") or {}, emoji, (reactor_id,))


def add_reaction_verified(token: str, channel_id: str, timestamp: str, emoji: str, *, reactor_id: str) -> bool:
    """``add_reaction`` plus an immediate verify-by-reread that the emoji actually landed.

    ``add_reaction``'s own ``ok: true`` (or ``already_reacted``) response is
    necessary but not sufficient — Slack has been observed to accept a
    ``reactions.add`` call whose effect is not yet visible on a subsequent
    read. This wraps the raw post with an independent ``reactions.get``
    re-read via :func:`teatree.core.verify_by_reread.verify_by_reread` before
    trusting the write. Returns ``False`` both when the write itself failed
    and when the reread could not confirm it — either way the caller may
    safely retry on the next tick, since ``reactions.add`` is idempotent. *reactor_id* is the
    user id of *token*: a colleague holding the same emoji never confirms it, and an
    unknown reactor ("") never confirms anything.
    """
    from teatree.core.verify_by_reread import verify_by_reread

    if not add_reaction(token, channel_id, timestamp, emoji, reactor_id=reactor_id):
        return False
    outcome = verify_by_reread(
        label=f"slack_reaction:{channel_id}:{timestamp}:{emoji}",
        reread=lambda: _reread_reaction_present(token, channel_id, timestamp, emoji, reactor_id),
    )
    if not outcome.confirmed:
        logger.warning(
            "Slack reactions.add(%s) on %s/%s not confirmed by reread: %s",
            emoji,
            channel_id,
            timestamp,
            outcome.reason,
        )
    return outcome.confirmed


def _iter_pr_permalinks(ticket: "Ticket") -> list[str]:
    """Collect non-empty ``review_permalink`` values from the ticket's PRs."""
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    prs = extra.get("prs", {})
    if not isinstance(prs, dict):
        return []
    permalinks: list[str] = []
    for pr in prs.values():
        if not isinstance(pr, dict):
            continue
        permalink = pr.get("review_permalink")
        if isinstance(permalink, str) and permalink:
            permalinks.append(permalink)
    return permalinks


def _transition_targets(ticket: "Ticket") -> list[tuple[str, str]]:
    return [
        (link.channel, link.ts)
        for permalink in _iter_pr_permalinks(ticket)
        if (link := SlackPermalink.parse(permalink))
    ]


def add_reactions_for_transition(ticket: "Ticket", transition_name: str) -> int:
    """Add the emoji mapped to *transition_name* to every PR permalink.

    Returns the number of successful reaction posts.  Missing credentials,
    missing permalinks, and unmapped transitions are all silent no-ops.

    Engagement emojis (``eyes``, ``hand``, ``raised_hand``) are gated when
    ``ticket.role == "author"``: the loop user is the PR's author, so an
    "I'm engaging" reaction on the author's own review-channel broadcast
    misrepresents the author as reviewing their own MR. Outcome emojis
    (``tada``, ``arrows_counterclockwise``) post regardless because they
    communicate state rather than engagement.
    """
    overlay = get_overlay(name=ticket.overlay or None)
    emoji = overlay.config.get_transition_emojis().get(transition_name)
    if not emoji or emoji == APPROVAL_CHECK_EMOJI:
        return 0

    if emoji in _ENGAGEMENT_EMOJIS and _ticket_role(ticket) == "author":
        logger.info(
            "Skipping %s reaction on authored ticket %s (transition=%s) — "
            "author cannot signal engagement on their own PR broadcast.",
            emoji,
            getattr(ticket, "pk", "?"),
            transition_name,
        )
        return 0

    posted = 0
    for channel_id, timestamp in _transition_targets(ticket):
        token = _reaction_token(ticket.overlay or "", channel_id)
        if not token:
            continue
        try:
            success = add_reaction_verified(
                token, channel_id, timestamp, emoji, reactor_id=_reactor_id(ticket.overlay or "", token)
            )
        except SlackReactionError as exc:
            logger.warning("Slack reactions.add refused for %s/%s (emoji=%s): %s", channel_id, timestamp, emoji, exc)
            continue
        if success:
            posted += 1
    return posted


def _ticket_role(ticket: "Ticket") -> str:
    """Return ``ticket.role`` as a plain string, defaulting to ``"author"``.

    ``Ticket.role`` is a CharField backed by :class:`Ticket.Role` text choices;
    callers in tests may pass a ``SimpleNamespace`` without the attribute, so
    fall back to the model default (``author``) the same way Django does.
    """
    return str(getattr(ticket, "role", "author") or "author")


def _reaction_token(overlay_name: str, channel_id: str) -> str:
    """The overlay's token under a ``*`` preset; otherwise the bot's, past the owner-DM destination check."""
    from teatree.core.backend_factory import messaging_from_overlay
    from teatree.core.on_behalf_gate_recorded import owner_voice_permitted

    if owner_voice_permitted():
        return get_overlay(name=overlay_name or None).config.get_slack_token()
    routed_token = getattr(messaging_from_overlay(overlay_name or None), "routed_token", None)
    if routed_token is None:
        return ""
    try:
        return routed_token(channel_id, as_bot=True)
    except OwnerDmOnlyError:
        return ""


def _reactor_id(overlay_name: str, token: str) -> str:
    """The Slack user id *token* reacts as: the admin for the personal token, else the bot; "" when unknown."""
    from teatree.core.backend_factory import messaging_from_overlay

    try:
        messaging = messaging_from_overlay(overlay_name or None)
    except Exception:
        logger.debug("reactor id unresolved for overlay %r", overlay_name, exc_info=True)
        return ""
    if messaging is None:
        return ""
    if token and token == getattr(messaging, "user_token", ""):
        return str(getattr(messaging, "user_id", "") or "")
    identity = resolve_own_identity(messaging)
    return identity.user_id if identity is not None else ""


class SlackReactionPublisher:
    """Adapts the module reaction functions to ``core.reaction_dispatch.ReactionPublisher``.

    Registered into the core registry by ``BackendsConfig.ready()`` so
    ``core.signals`` reaches the Slack reaction publisher without importing
    ``backends``.
    """

    @staticmethod
    def has_transition_target(ticket: "Ticket") -> bool:
        return bool(_transition_targets(ticket))

    def add_reactions_for_transition(self, ticket: "Ticket", transition_name: str) -> int:  # noqa: PLR6301 — reaction-dispatch seam method; on the instance by Protocol contract
        return add_reactions_for_transition(ticket, transition_name)
