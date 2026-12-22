"""The dashboard as a chat channel: each signed-in person talks to the factory there, with or without a chat connector.

A person's message is an inbound row like any chat message, sent as the person the sign-in is, so the answer cycle
routes it unchanged at that person's standing; the factory's answer is a :class:`~teatree.core.models.DashboardPost`.
"""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass

from django.db.models import Max
from django.utils import timezone

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import DashboardPost, OperatorIdentity, PendingChatInjection
from teatree.core.models.pending_chat_injection import DmContext
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of
from teatree.types import AskerLevel, RawAPIDict

DASHBOARD_CHANNEL = "dashboard"
FACTORY_VOICE = "dashboard-factory"
_MICROSECOND = dt.timedelta(microseconds=1)
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def on_dashboard(channel: str) -> bool:
    return channel == DASHBOARD_CHANNEL


def messaging_for_channel(
    channel: str, overlay: str, resolve: Callable[[str], MessagingBackend | None], *, sender: str = ""
) -> MessagingBackend | None:
    """The backend that speaks in *channel*: the dashboard's own for the dashboard, else the chat connector's."""
    return DashboardMessaging(overlay, sender=sender) if on_dashboard(channel) else resolve(overlay)


def sender_level(person: str) -> AskerLevel:
    """The standing a dashboard sender has: their sign-in's dashboard role, and nobody's for an unregistered key."""
    try:
        row = OperatorIdentity.objects.of(person, active=True) if person else None
    except ValueError:
        row = None
    role = dashboard_role_of(row.user) if row is not None else None
    if role is None:
        return AskerLevel.UNKNOWN
    return AskerLevel.ADMIN if role is DashRole.ADMIN else AskerLevel.COLLEAGUE


def sender_identity(channel: str, sender: str) -> str:
    """The identity key a message's sender stands for: a dashboard sender is already their person's key."""
    return sender if on_dashboard(channel) else f"slack:{sender}"


def standing_in(channel: str, sender: str, chat_standing: Callable[[], AskerLevel]) -> AskerLevel:
    """A dashboard sender ranks by their sign-in's role; a chat sender by the chat's own identity policy."""
    return sender_level(sender) if on_dashboard(channel) else chat_standing()


def say(text: str, *, person: str, overlay: str = "", thread_ts: str = "") -> PendingChatInjection | None:
    """Record what *person* wrote in the dashboard as the answer cycle's next message, addressed to the factory."""
    context = DmContext(user_id=person, thread_ts=thread_ts, bot_mention=True)
    return PendingChatInjection.record(
        channel=DASHBOARD_CHANNEL, slack_ts=_ChannelClock.next_ts(), text=text, overlay=overlay, context=context
    )


def record_factory_message(text: str, *, key: str = "", overlay: str = "", thread_ts: str = "") -> DashboardPost:
    """Write what the factory tells people to the dashboard, once per *key*; a chat, when set up, only mirrors it."""
    fields = {"overlay": overlay, "thread_ts": thread_ts, "text": text}
    if not key:
        return DashboardPost.objects.create(ts=_ChannelClock.next_ts(), **fields)
    post, _ = DashboardPost.objects.get_or_create(key=key, defaults={"ts": _ChannelClock.next_ts(), **fields})
    return post


def delivered_on_the_dashboard(text: str, *, key: str) -> tuple[str, str]:
    """The channel and timestamp of a message whose dashboard record is its whole delivery."""
    return DASHBOARD_CHANNEL, record_factory_message(text, key=key).ts


class _ChannelClock:
    @staticmethod
    def micros(ts: str) -> int:
        whole, _, fraction = ts.partition(".")
        return int(whole) * 1_000_000 + int(fraction.ljust(6, "0")[:6])

    @classmethod
    def next_ts(cls) -> str:
        """A timestamp after every one the channel holds, so two messages in one microsecond stay two."""
        said = PendingChatInjection.objects.filter(channel=DASHBOARD_CHANNEL).aggregate(last=Max("slack_ts"))["last"]
        posted = DashboardPost.objects.aggregate(last=Max("ts"))["last"]
        latest = max((cls.micros(ts) for ts in (said, posted) if ts), default=0)
        micros = max((timezone.now() - _EPOCH) // _MICROSECOND, latest + 1)
        return f"{micros // 1_000_000}.{micros % 1_000_000:06d}"


@dataclass(frozen=True, slots=True)
class Conversation:
    opening: RawAPIDict
    replies: tuple[RawAPIDict, ...]


class DashboardMessaging:
    def __init__(self, overlay: str = "", *, sender: str = "") -> None:
        self.overlay = overlay
        self.sender = sender

    @property
    def user_id(self) -> str:
        """The admin a message in this channel is answered for, so the owner checks of the answer path see them."""
        return self.sender if sender_level(self.sender) is AskerLevel.ADMIN else ""

    def post_message(
        self, *, channel: str, text: str, thread_ts: str = "", blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict:
        del blocks
        return self._recorded(channel, text, thread_ts)

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        return self._recorded(channel, text, ts)

    def post_routed(
        self,
        *,
        channel: str,
        text: str,
        thread_ts: str = "",
        as_bot: bool = False,
        blocks: list[RawAPIDict] | None = None,
    ) -> RawAPIDict:
        del as_bot, blocks
        return self._recorded(channel, text, thread_ts)

    def _recorded(self, channel: str, text: str, thread_ts: str) -> RawAPIDict:
        post = record_factory_message(text, overlay=self.overlay, thread_ts=thread_ts)
        return {"ok": True, "ts": post.ts, "channel": channel}

    @staticmethod
    def update_message(*, channel: str, ts: str, text: str, blocks: list[RawAPIDict]) -> RawAPIDict:
        del blocks
        DashboardPost.objects.filter(ts=ts).update(text=text)
        return {"ok": True, "ts": ts, "channel": channel}

    @staticmethod
    def react(*, channel: str, ts: str, emoji: str) -> RawAPIDict:
        del channel, ts, emoji
        return {"ok": True}

    @staticmethod
    def react_routed(*, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        del channel, ts, emoji, as_bot
        return {"ok": True}

    @staticmethod
    def open_dm(user_id: str) -> str:
        del user_id
        return DASHBOARD_CHANNEL

    @staticmethod
    def get_permalink(*, channel: str, ts: str) -> str:
        del channel, ts
        return ""

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        del channel
        return next((message for message in self.messages() if message["ts"] == ts), {})

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        del channel
        return [message for message in self.messages() if thread_ts in {message["ts"], message["thread_ts"]}]

    def fetch_channel_history(self, *, channel: str, limit: int = 50) -> list[RawAPIDict]:
        del channel
        return self.messages()[-limit:]

    def fetch_channel_history_or_refuse(self, *, channel: str, limit: int = 50) -> list[RawAPIDict]:
        return self.fetch_channel_history(channel=channel, limit=limit)

    @staticmethod
    def is_own_message(message: RawAPIDict) -> bool:
        return message.get("user") == FACTORY_VOICE

    @staticmethod
    def fetch_mentions(*, since: str = "") -> list[RawAPIDict]:
        del since
        return []

    @staticmethod
    def fetch_reactions(*, since: str = "") -> list[RawAPIDict]:
        del since
        return []

    @staticmethod
    def resolve_user_id(handle: str) -> str:
        return handle

    @staticmethod
    def resolve_unique_active_user_id(handle: str) -> str:
        return handle

    @staticmethod
    def is_human_user(user_id: str) -> bool:
        return sender_level(user_id) is not AskerLevel.UNKNOWN

    @staticmethod
    def resolve_usergroup_id(handle: str) -> str:
        del handle
        return ""

    @staticmethod
    def auth_test() -> RawAPIDict:
        return {"ok": True, "user_id": FACTORY_VOICE}

    def conversations(self, person: str, *, admin: bool) -> list[Conversation]:
        """Each thread *person* opened, or every thread for an admin, with its replies, the newest thread first."""
        messages = self.messages()
        openings = [
            message for message in messages if not message["thread_ts"] and (admin or message["user"] == person)
        ]
        return [
            Conversation(opening, tuple(message for message in messages if message["thread_ts"] == opening["ts"]))
            for opening in reversed(openings)
        ]

    def may_reply(self, person: str, thread_ts: str, *, admin: bool) -> bool:
        return any(conversation.opening["ts"] == thread_ts for conversation in self.conversations(person, admin=admin))

    def messages(self) -> list[RawAPIDict]:
        """Everything said in the dashboard channel, the person's and the factory's, oldest first."""
        said = PendingChatInjection.objects.filter(overlay=self.overlay, channel=DASHBOARD_CHANNEL)
        posted = DashboardPost.objects.filter(overlay__in={self.overlay, ""})
        return sorted(
            [
                *(_message(row.slack_ts, row.thread_ts, row.user_id, row.text) for row in said),
                *(_message(row.ts, row.thread_ts, FACTORY_VOICE, row.text) for row in posted),
            ],
            key=lambda message: _ChannelClock.micros(message["ts"]),
        )


def _message(ts: str, thread_ts: str, user: str, text: str) -> RawAPIDict:
    return {"ts": ts, "thread_ts": thread_ts, "user": user, "text": text}
