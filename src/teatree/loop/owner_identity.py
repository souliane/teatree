"""Who the configured Slack owner is, who is asking, and which stored DM rows are the owner's.

The one identity policy every inbound Slack path shares. :func:`asker_level` is the one answer to "who is
asking": the overlay's identity hook answers it from the registry its MCP role hook also reads; without one, an
admin is the configured owner or an active admin with a Slack identity, a colleague any other active registered
person, and anyone else unknown. Every consumer
of stored rows reads only the rows the owner sent. An owner id that cannot be read is nobody, so every check fails
closed.
"""

import re
from dataclasses import dataclass
from typing import Protocol

from django.core.exceptions import ImproperlyConfigured

from teatree.core.operator_auth.registered_slack_people import (
    is_a_registered_admin,
    registered_colleague_slack_ids,
    registered_operator_slack_ids,
)
from teatree.types import AskerLevel, RawAPIDict
from teatree.utils.overlay_reader import all_overlays

_MENTIONED_USER = re.compile(r"<@([^|>]+)(?:\|[^>]*)?>")


def mentioned_user_ids(text: str) -> set[str]:
    return set(_MENTIONED_USER.findall(text))


class _OwnerIdentityHook(Protocol):
    def delivery_id(self, backend: object) -> str: ...

    def is_owner(self, user_id: object, configured: str) -> bool: ...

    def level(self, user_id: object, owner_id: str) -> AskerLevel: ...


def _owner_identity_hook() -> _OwnerIdentityHook | None:
    try:
        identities = (overlay.owner_identity for overlay in all_overlays().values())
        return next((hook for hook in identities if hook is not None), None)
    except ImproperlyConfigured:
        return None


def configured_owner_id(backend: object) -> str:
    identity = _owner_identity_hook()
    if identity is not None:
        return identity.delivery_id(backend)
    return str(getattr(backend, "user_id", "") or "")


def is_the_owner(user_id: object, owner_user_id: str) -> bool:
    identity = _owner_identity_hook()
    if identity is not None:
        return identity.is_owner(user_id, owner_user_id)
    return bool(owner_user_id) and user_id == owner_user_id


def sent_by_owner(event: RawAPIDict, owner_user_id: str) -> bool:
    return is_the_owner(event.get("user"), owner_user_id)


class OwnerAuthorship:
    """Whether the owner in person wrote a message; ``None`` for a bot post or an unknown owner or author."""

    @staticmethod
    def judge(message: RawAPIDict, owner_user_id: str) -> bool | None:
        bot = bool(message.get("bot_id")) or message.get("subtype") == "bot_message"
        user = message.get("user")
        if bot or not owner_user_id.strip() or not isinstance(user, str) or not user.strip():
            return None
        return sent_by_owner(message, owner_user_id)

    @classmethod
    def judge_for(cls, message: RawAPIDict, backend: object) -> bool | None:
        """:meth:`judge` against the owner *backend* delivers to."""
        return cls.judge(message, configured_owner_id(backend))


def _level_of(user_id: object, owner_user_id: str) -> AskerLevel:
    identity = _owner_identity_hook()
    if identity is not None:
        return identity.level(user_id, owner_user_id)
    if (bool(owner_user_id) and user_id == owner_user_id) or is_a_registered_admin(user_id):
        return AskerLevel.ADMIN
    if user_id in registered_colleague_slack_ids() or user_id in registered_operator_slack_ids():
        return AskerLevel.COLLEAGUE
    return AskerLevel.UNKNOWN


def owner_is_readable(backend: object) -> bool:
    return bool(configured_owner_id(backend))


def asker_level(user_id: object, backend: object) -> AskerLevel:
    return _level_of(user_id, configured_owner_id(backend))


def sent_by_operator(event: RawAPIDict, owner_user_id: str) -> bool:
    return _level_of(event.get("user"), owner_user_id) is AskerLevel.ADMIN


def is_direct_message(event: RawAPIDict) -> bool:
    return event.get("type") == "message" and event.get("channel_type") == "im"


def _speaker_and_place(item: RawAPIDict) -> tuple[object, object]:
    """Who spoke and where, for the three inputs a dm_only bot can take: a DM, a reaction, a button tap."""
    kind = item.get("type")
    if kind == "message" and item.get("channel_type") == "im" and not item.get("bot_id"):
        return item.get("user"), item.get("channel")
    if kind == "reaction_added":
        reacted_to = item.get("item")
        return item.get("user"), reacted_to.get("channel") if isinstance(reacted_to, dict) else None
    if kind == "block_actions":
        user, channel = item.get("user"), item.get("channel")
        return (user.get("id") if isinstance(user, dict) else None), (
            channel.get("id") if isinstance(channel, dict) else None
        )
    return None, None


@dataclass(frozen=True, slots=True)
class OwnerDmOnly:
    """The owner-DM pin's admission rule, for one messaging backend: its configured owner, in the owner's configured DM.

    It applies to a bot the deployment pins to its owner. Both ids are the configured ones, so an unset id admits
    nothing; no admin row, operator, colleague tier or mention widens it.
    """

    backend: object

    @property
    def applies(self) -> bool:
        return getattr(self.backend, "pinned_to_owner", False) is True

    def speaker(self, user_id: object, channel: object) -> bool:
        owner, dm_channel = getattr(self.backend, "user_id", ""), getattr(self.backend, "owner_dm_channel", "")
        return (
            isinstance(owner, str)
            and isinstance(dm_channel, str)
            and bool(owner)
            and bool(dm_channel)
            and (user_id == owner and channel == dm_channel)
        )

    def admits_before_disk(self, item: RawAPIDict, *, pinned: bool) -> bool:
        """Whether the listener may keep *item*, an event or a button tap, before anything is stored or acted on.

        A pinned bot keeps only its owner's input in the owner's own DM. Under the pin nothing else is kept, so no
        backend, a noop one or one built before the pin keeps nothing; without the pin every input is kept.
        """
        if self.applies:
            return self.speaker(*_speaker_and_place(item))
        return not pinned

    def admits_unit(self, user_id: object, channel: object) -> bool:
        """Whether a recorded row may still be served: any row unless the bot is pinned to its owner's own DM."""
        return not self.applies or self.speaker(user_id, channel)

    def admits_message(self, event: RawAPIDict, *, mention: bool) -> bool:
        """The answer cycle's entry for a pinned bot: the owner's message in the owner's DM, never a mention."""
        return not mention and event.get("type") == "message" and self.speaker(*_speaker_and_place(event))


def reaches_the_answer_cycle(event: RawAPIDict, backend: object, *, mention: bool) -> bool:
    """Whether the answer cycle takes *event*: an admin's, a colleague's DM or mention of the bot, a stranger's DM.

    A stranger is refused once, so it is recorded only while the owner id is readable and only when a person wrote
    it; a colleague's mention counts only when the bot's own id is in its text, and a stranger's mention never does.
    A bot pinned to its owner takes only the owner's message in the owner's own DM: no refusal, colleague or mention.
    """
    if (owner_dm := OwnerDmOnly(backend)).applies:
        return owner_dm.admits_message(event, mention=mention)
    level = asker_level(event.get("user"), backend)
    if level is AskerLevel.ADMIN:
        return True
    if mention:
        return level is AskerLevel.COLLEAGUE and _names_the_bot(event, backend)
    if not is_direct_message(event):
        return False
    return level is AskerLevel.COLLEAGUE or (owner_is_readable(backend) and _is_a_person(event))


def _names_the_bot(event: RawAPIDict, backend: object) -> bool:
    """An unreadable bot identity names nobody, so the mention is not taken."""
    is_own = getattr(backend, "is_own_message", None)
    text = event.get("text")
    if not callable(is_own) or not isinstance(text, str):
        return False
    return any(is_own({"user": user_id}) for user_id in mentioned_user_ids(text))


def _is_a_person(event: RawAPIDict) -> bool:
    user = event.get("user")
    return isinstance(user, str) and bool(user) and not event.get("bot_id") and not event.get("subtype")
