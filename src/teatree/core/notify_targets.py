"""DM-target resolution for the bot→user egress (split out of ``teatree.core.notify``).

The "who does the bot DM, and on which channel" concern: the canonical
owner-id and DM-channel resolvers shared by every DM call
site (the :func:`teatree.core.notify.notify_user` egress and the
live-post-approval CLI verifier). Both walk the identical
overlay→sole-overlay→empty order so a change to the resolution order can
never drift between two private copies. Re-exported from ``teatree.core.notify`` so existing
``from teatree.core.notify import resolve_user_id`` call sites are unchanged.
"""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from html import escape
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from teatree.config import load_config
from teatree.core.operator_auth.registered_slack_people import registered_operator_slack_ids
from teatree.types import RawAPIDict, question_card_kind
from teatree.utils.overlay_pin import pinned_overlay_name
from teatree.utils.overlay_reader import all_overlays

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.core.models import DeferredQuestion, Ticket


@runtime_checkable
class OperatorDmConfigurable(Protocol):
    def allow_operator_dms(self, resolver: Callable[[], frozenset[str]]) -> None: ...


@dataclass(frozen=True, slots=True)
class Addressee:
    user_id: str
    is_owner: bool = True
    fallback_requester: str = ""
    channel: str = ""
    #: An admin card with no admin channel set: it is not posted, never sent to one admin's private chat.
    waits_for_channel: bool = False
    #: The registered person a question names, whom ``user_id`` reaches in chat only when they have a chat account.
    person: str = ""
    #: What a question to one colleague is about (an address or a project path), and whether it goes out as written.
    about: str = field(default="", compare=False)
    as_written: bool = field(default=False, compare=False)

    @staticmethod
    def admin_channel_for(question: "DeferredQuestion") -> str:
        """The admin channel *question* is posted in; empty when it is no admin card or no channel is set."""
        return admin_card_channel() if question_card_kind(question) is not None else ""

    @staticmethod
    def admins_read_alone(destination: str) -> bool:
        """Whether only the factory's admins read *destination*: the admin card channel, or one admin's own chat."""
        channel = admin_card_channel()
        return (bool(channel) and destination == channel) or destination in registered_operator_slack_ids()


def admin_card_channel() -> str:
    """The channel every admin card is posted in; empty leaves admin cards unposted."""
    from teatree.config import cold_reader

    return cold_reader.str_setting("admin_card_channel")


def _admin_channel_addressee(owner_id: str, *, unreachable_requester: str = "") -> Addressee:
    """A message with no reachable requester: the admin channel, or a wait when none is set."""
    if channel := admin_card_channel():
        return Addressee(owner_id, is_owner=False, channel=channel, fallback_requester=unreachable_requester)
    return Addressee("", is_owner=False, waits_for_channel=True, fallback_requester=unreachable_requester)


def addressee_for(ticket: "Ticket", *, owner_id: str | None = None) -> Addressee:
    from teatree.core.models.operator_identity import OperatorIdentity

    owner = resolve_user_id() if owner_id is None else owner_id
    if not ticket.requested_by:
        # A conversation answers in the thread it was started in; only other work with no requester goes to the admins.
        return Addressee(owner) if ticket.is_conversation() else _admin_channel_addressee(owner)
    try:
        identity = OperatorIdentity.objects.of(ticket.requested_by, active=True)
    except ValueError:
        return Addressee(owner)
    if identity is None:
        return Addressee(owner)
    if (slack := identity.on("slack")) is None:
        return _admin_channel_addressee(owner, unreachable_requester=identity.key)
    return Addressee(slack.handle, is_owner=slack.handle == owner)


def resolve_ticket_addressee(
    ticket_id: int | None, *, owner_id: str, question_id: int | None = None, factory_wide: bool = False
) -> Addressee:
    from teatree.core.models import DeferredQuestion, Ticket

    if question_id is not None and (question := DeferredQuestion.objects.filter(pk=question_id).first()) is not None:
        return question_addressee(question, owner_id=owner_id)
    if factory_wide:
        return _admin_channel_addressee(owner_id)
    if ticket_id is None:
        return Addressee(owner_id)

    ticket = Ticket.objects.filter(pk=ticket_id).first()
    return addressee_for(ticket, owner_id=owner_id) if ticket is not None else Addressee(owner_id)


def question_addressee(question: "DeferredQuestion", *, owner_id: str) -> Addressee:
    """Where *question* goes: one colleague its overlay names, else the admin channel for an admin card.

    An admin card never reaches one admin's private chat: with no channel set it waits. A question its ticket's
    overlay routes to one colleague (the assignee) keeps that route whether or not the channel is set.
    """
    if question_card_kind(question) is None:
        return _ticket_route(question, owner_id=owner_id)
    colleague = _overlay_route(question, owner_id=owner_id)
    if colleague is not None and not colleague.is_owner:
        return colleague
    return replace(_admin_channel_addressee(owner_id), person=colleague.person if colleague is not None else "")


def _overlay_route(question: "DeferredQuestion", *, owner_id: str) -> Addressee | None:
    """The target the question's ticket overlay names, ``None`` when it names none; an admin target is marked owner."""
    from teatree.core.owner_dm import question_ticket

    ticket_id = question_ticket.single_question_ticket_id(question)
    if ticket_id is None:
        return None
    ticket = question_ticket.Ticket.objects.get(pk=ticket_id)
    overlay = all_overlays().get(ticket.overlay)
    route = overlay.planning_question_recipient if overlay is not None else None
    if route is None or (target := route(question, ticket, owner_id)) is None:
        return None
    return replace(target, **question_ticket.sent_with(question, ticket))


def _ticket_route(question: "DeferredQuestion", *, owner_id: str) -> Addressee:
    from teatree.core.owner_dm import question_ticket

    if (target := _overlay_route(question, owner_id=owner_id)) is not None:
        return target
    return resolve_ticket_addressee(question_ticket.single_question_ticket_id(question), owner_id=owner_id)


def label_fallback(text: str, blocks: list[RawAPIDict] | None, requester: str) -> tuple[str, list[RawAPIDict] | None]:
    if not requester:
        return text, blocks
    label = f"Requester: {escape(requester, quote=False)}"
    section: RawAPIDict = {"type": "section", "text": {"type": "mrkdwn", "text": label}}
    labeled_blocks: list[RawAPIDict] | None = [section, *blocks] if blocks is not None else None
    return f"{label}\n{text}", labeled_blocks


def configure_operator_dm_policy(backend: "MessagingBackend | None") -> "MessagingBackend | None":
    if isinstance(backend, OperatorDmConfigurable):
        backend.allow_operator_dms(registered_operator_slack_ids)
    return backend


def resolve_user_id() -> str:
    """Resolve the Slack user id to mention (overlay override → sole overlay → empty).

    The per-overlay id comes from the DB overlays registry (still injected into
    ``load_config().raw["overlays"]``).

    The final ``sole overlay`` tier is the env-independent fallback that mirrors
    :func:`teatree.core.backend_factory.messaging_from_overlay` — the headless
    worker that DMs the owner does NOT export ``T3_OVERLAY_NAME``, so the
    overlay-scoped tier is skipped. When exactly one overlay is registered there
    is no ambiguity, so its own ``slack_user_id`` resolves without depending on the env var being set.
    """
    cfg = load_config().raw
    overlay_name = pinned_overlay_name()
    overlays = cfg.get("overlays") or {}
    if overlay_name and isinstance(overlays.get(overlay_name), dict):
        user_id = overlays[overlay_name].get("slack_user_id", "")
        if user_id:
            return str(user_id)
    return _sole_overlay_field(overlays, "slack_user_id")


def resolve_user_channel() -> str:
    """Resolve the Slack DM channel id the user reads (overlay → sole overlay → empty).

    Walks the SAME overlay→sole-overlay→empty order :func:`resolve_user_id` uses. Both DM-channel call sites
    (the bot→user DM path and the live-post-approval CLI verifier) consult this single helper.

    An empty return means no channel is recorded; the caller opens a DM to the resolved user_id
    (``open_im_channel``) rather than pinning to a specific ``D...`` channel.
    """
    cfg = load_config().raw
    overlay_name = pinned_overlay_name()
    overlays = cfg.get("overlays") or {}
    if overlay_name and isinstance(overlays.get(overlay_name), dict):
        channel = overlays[overlay_name].get("slack_user_channel", "")
        if channel:
            return str(channel)
    return _sole_overlay_field(overlays, "slack_user_channel")


def _sole_overlay_field(overlays: dict, key: str) -> str:
    """Return the sole registered overlay's ``key`` value, or ``""``.

    Env-independent fallback for the DM-target resolvers: when the active
    overlay is ambiguous (``T3_OVERLAY_NAME`` unset in the headless worker)
    a single registered overlay is
    unambiguous — its own value is the right target. Returns ``""`` when
    zero or more than one overlay is registered (ambiguous), so a
    multi-overlay box never silently picks the wrong owner.
    """
    if len(overlays) != 1:
        return ""
    entry = next(iter(overlays.values()))
    if not isinstance(entry, dict):
        return ""
    return str(entry.get(key, "") or "")


__all__ = [
    "Addressee",
    "addressee_for",
    "admin_card_channel",
    "configure_operator_dm_policy",
    "label_fallback",
    "question_addressee",
    "resolve_ticket_addressee",
    "resolve_user_channel",
    "resolve_user_id",
]
