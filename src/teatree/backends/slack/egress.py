"""Every outbound Slack write, split out of ``bot.py``.

``SlackBotBackend`` keeps the credential/identity facade and the read surface;
the wire calls that PUBLISH — a post, a reaction, and their two
destination-routed variants — live here, so payload assembly and the
voice/token gate sit together instead of being re-derived per method.

The single-emoji refusal deliberately stays at the caller: it must run before
``_channel_token``, which can fire a live Connect-membership probe, so a body
that will be refused never costs an API call.

None of these reaches the Slack API itself. Each takes the backend's ``_post``
as *poster*, so they inherit its bounded-retry transport, its idempotency
classification, and the ``chat.postMessage`` wrap seam — matching how
``open_im_channel`` and the other web helpers are already wired.
"""

import dataclasses
from functools import cache
from typing import TYPE_CHECKING, Protocol, cast

from teatree.core.publishing.slack_blocks import scanned_text
from teatree.types import RawAPIDict

type SlackPayload = dict[str, object]

if TYPE_CHECKING:
    from teatree.core.owner_dm.admin_post_contract import AdminMessage


@dataclasses.dataclass(frozen=True, kw_only=True)
class ChatMessage:
    """What to say and where — the parts of a post that are not credentials."""

    channel: str
    text: str
    thread_ts: str = ""
    blocks: list[RawAPIDict] | None = None

    def payload(self) -> SlackPayload:
        payload: SlackPayload = {"channel": self.channel, "text": self.text}
        if self.thread_ts:
            payload["thread_ts"] = self.thread_ts
        if self.blocks:
            payload["blocks"] = self.blocks  # ``text`` stays the notification + degradation fallback
        return payload

    def for_admins(self) -> "AdminMessage":
        from teatree.core.owner_dm.admin_post_contract import AdminMessage

        return AdminMessage(channel=self.channel, text=self.text, thread_ts=self.thread_ts, blocks=self.blocks)

    def check_review_channel(self) -> None:
        """Refuse a review-channel post that ``teatree.core.review.review_channel.send`` did not sanction."""
        from teatree.core.review import review_channel

        review_channel.check_wire(self.channel, scanned_text(self.text, self.blocks), thread_ts=self.thread_ts)


class Poster(Protocol):
    """``SlackBotBackend._post``, structurally typed so this module stays a leaf."""

    def __call__(
        self,
        method: str,
        payload: SlackPayload,
        *,
        token: str = "",
        idempotent: bool = True,
    ) -> RawAPIDict: ...  # pragma: no branch


class Reader(Protocol):
    """``SlackBotBackend.get``: a read under the token the write will use."""

    def __call__(
        self, method: str, params: dict[str, str | int], *, token: str = ""
    ) -> RawAPIDict: ...  # pragma: no branch


class VoiceGate(Protocol):
    """The voice/token mismatch check ``publish`` runs before publishing."""

    def check(self, *, text: str, channel: str, token: str) -> None: ...  # pragma: no branch


def publish(
    poster: Poster,
    *,
    token: str,
    voice_gate: VoiceGate,
    message: ChatMessage,
) -> RawAPIDict:
    """Post *message* under the Connect-membership-chosen *token*, after the voice gate reads every text it shows."""
    voice_gate.check(text=scanned_text(message.text, message.blocks), channel=message.channel, token=token)
    from teatree.core.owner_dm import admin_post_contract

    admin_post_contract.check(message.for_admins())
    message.check_review_channel()
    answer = poster("chat.postMessage", message.payload(), token=token, idempotent=False)
    admin_post_contract.delivered(message.for_admins(), answer)
    return answer


@dataclasses.dataclass(frozen=True, kw_only=True)
class ChatUpdate:
    """A message to replace in place; *blocks* are required, as Slack keeps the old ones when an update omits them."""

    channel: str
    ts: str
    text: str
    blocks: list[RawAPIDict]

    def payload(self) -> SlackPayload:
        if not self.blocks:
            msg = "an update must carry blocks: Slack keeps the previous blocks when an update omits them"
            raise ValueError(msg)
        return {"channel": self.channel, "ts": self.ts, "text": self.text, "blocks": self.blocks}

    def for_admins(self) -> "AdminMessage":
        from teatree.core.owner_dm.admin_post_contract import AdminMessage

        return AdminMessage(channel=self.channel, text=self.text, blocks=self.blocks, replaces=self.ts)


def update(poster: Poster, *, token: str, message: ChatUpdate) -> RawAPIDict:
    """Replace the message at (*message.channel*, *message.ts*) under the Connect-membership-chosen *token*."""
    from teatree.core.owner_dm import admin_post_contract
    from teatree.core.review import review_channel

    admin_post_contract.check(message.for_admins())
    review_channel.check_wire(message.channel, scanned_text(message.text, message.blocks), edit=True)
    answer = poster("chat.update", message.payload(), token=token)
    admin_post_contract.delivered(message.for_admins(), answer)
    return answer


def update_text(poster: Poster, *, token: str, channel: str, ts: str, text: str) -> RawAPIDict:
    """Replace a message's text, shown as one mrkdwn section because an update must carry blocks."""
    blocks: list[RawAPIDict] = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    return update(poster, token=token, message=ChatUpdate(channel=channel, ts=ts, text=text, blocks=blocks))


def delete_message(poster: Poster, *, token: str, channel: str, ts: str) -> RawAPIDict:
    """Delete the message at (*channel*, *ts*); Slack lets a token delete only what that token's app posted."""
    return poster("chat.delete", {"channel": channel, "ts": ts}, token=token)


@dataclasses.dataclass(frozen=True, kw_only=True)
class ReactionTarget:
    """The message a reaction goes on, the token it goes out under, and the user ids that are the factory's own."""

    channel: str
    ts: str
    token: str
    own_ids: frozenset[str]
    owner_id: str = ""


ALREADY_SAID: RawAPIDict = {"ok": False, "error": "already_reacted"}


def read_reactions(read: Reader, *, token: str, channel: str, ts: str) -> RawAPIDict:
    """``reactions.get`` for one message, a thread reply included, with every reactor listed."""
    return read("reactions.get", {"channel": channel, "timestamp": ts, "full": "true"}, token=token)


def add_reaction(poster: Poster, read: Reader, *, target: ReactionTarget, emoji: str) -> RawAPIDict:
    """Add *emoji* unless the judge refuses it or the message, read now, already carries it from a counted holder."""
    from teatree.core.publishing.reaction_claims import (
        Holders,
        ReactionRefusal,
        ReviewRootAuthor,
        already_said,
        holders_of,
        judge_reaction,
        said_by,
    )

    channel, ts, token = target.channel, target.ts, target.token
    if not token:
        return {}
    refusal = ReactionRefusal(channel, ts, emoji)
    if response := refusal.recorded_response():
        return response

    @cache
    def read_current() -> RawAPIDict:
        return read_reactions(read, token=token, channel=channel, ts=ts)

    def root() -> RawAPIDict:
        answer = read_current()
        return cast("RawAPIDict", answer.get("message") or {}) if answer.get("ok") else {}

    judged = judge_reaction(
        channel=channel, ts=ts, emoji=emoji, author=ReviewRootAuthor.with_owner_id(root, target.owner_id)
    )
    name = judged.enforce()
    current = read_current()
    if current.get("ok"):
        message = cast("RawAPIDict", current.get("message") or {})
        said = (
            said_by(name, message, target.own_ids)
            if judged.ours
            else already_said(name, message, target.own_ids, channel=channel, ts=ts)
        )
        if said:
            return dict(ALREADY_SAID)
    elif holders_of(name) is Holders.ANYONE:
        return {"ok": False, "error": f"reactions_unreadable: {current.get('error') or 'no answer'}"}
    response = poster("reactions.add", {"channel": channel, "timestamp": ts, "name": name}, token=token)
    if not response.get("ok"):
        refusal.record_permanent_refusal(str(response.get("error") or ""))
    return response


def remove_reaction(poster: Poster, *, token: str, channel: str, ts: str, emoji: str) -> RawAPIDict:
    """Slack removes only the reaction *token*'s own identity placed."""
    return poster("reactions.remove", {"channel": channel, "timestamp": ts, "name": emoji}, token=token)


def publish_routed(poster: Poster, *, token: str, message: ChatMessage) -> RawAPIDict:
    """Post *message* under the destination-chosen *token*.

    The deterministic edge for ``t3 <overlay> notify post``. Returns the raw
    Slack body so the CLI can inspect ``ok`` / ``error``; ``{}`` when no token at
    all is configured, so no post is attempted without a credential.
    """
    if not token:
        return {}
    from teatree.core.owner_dm import admin_post_contract

    admin_post_contract.check(message.for_admins())
    message.check_review_channel()
    answer = poster("chat.postMessage", message.payload(), token=token, idempotent=False)
    admin_post_contract.delivered(message.for_admins(), answer)
    return answer
