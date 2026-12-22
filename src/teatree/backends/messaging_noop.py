"""``NoopMessagingBackend`` — default for overlays that don't declare a chat backend."""

from typing import ClassVar

from teatree.core.backend_protocols import MessagingReadRefusedError
from teatree.types import ChannelReadRefusedError, RawAPIDict


class NoopMessagingBackend:
    """Inert MessagingBackend — silently drops outbound, returns nothing inbound.

    Selected when an overlay sets ``messaging_backend = "noop"`` (the default)
    or omits the field entirely. Allows agents and scanners to call the
    Protocol uniformly without per-call ``if backend is not None`` guards.

    ``is_noop`` is the capability marker ``core`` consults where a REAL
    transport is required (owner DMs, ``resolve_owner_dm_backend``): ``core``
    cannot import this class (the core → backends DAG cut), so the
    marker travels on the instance instead of an ``isinstance`` check.
    """

    is_noop: ClassVar[bool] = True

    @staticmethod
    def fetch_mentions(*, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    @staticmethod
    def fetch_reactions(*, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    @staticmethod
    def fetch_message(*, channel: str, ts: str) -> RawAPIDict:
        _ = channel, ts
        return {}

    @staticmethod
    def fetch_thread_replies(*, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = channel, thread_ts
        return []

    @staticmethod
    def fetch_channel_history(*, channel: str, limit: int = 50) -> list[RawAPIDict]:
        _ = channel, limit
        return []

    @staticmethod
    def fetch_channel_history_or_refuse(*, channel: str, limit: int = 50) -> list[RawAPIDict]:
        _ = limit
        raise ChannelReadRefusedError(channel, "noop_messaging_backend")

    @staticmethod
    def post_message(
        *,
        channel: str,
        text: str,
        thread_ts: str = "",
        blocks: list[RawAPIDict] | None = None,
    ) -> RawAPIDict:
        _ = channel, text, thread_ts, blocks
        return {}

    @staticmethod
    def post_reply(*, channel: str, ts: str, text: str) -> RawAPIDict:
        _ = channel, ts, text
        return {}

    @staticmethod
    def update_message(*, channel: str, ts: str, text: str, blocks: list[RawAPIDict]) -> RawAPIDict:
        _ = channel, ts, text, blocks
        return {}

    @staticmethod
    def open_dm(user_id: str) -> str:
        _ = user_id
        return ""

    @staticmethod
    def get_permalink(*, channel: str, ts: str) -> str:
        _ = channel, ts
        return ""

    @staticmethod
    def react(*, channel: str, ts: str, emoji: str) -> RawAPIDict:
        _ = channel, ts, emoji
        return {}

    @staticmethod
    def post_routed(
        *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False, blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict:
        _ = channel, text, thread_ts, as_bot, blocks
        return {}

    @staticmethod
    def react_routed(*, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        _ = channel, ts, emoji, as_bot
        return {}

    @staticmethod
    def resolve_user_id(handle: str) -> str:
        _ = handle
        return ""

    @staticmethod
    def resolve_unique_active_user_id(handle: str) -> str:
        _ = handle
        return ""

    @staticmethod
    def is_human_user(user_id: str) -> bool:
        method, error_code = "users.info", "noop_messaging_backend"
        raise MessagingReadRefusedError(method, user_id, error_code)

    @staticmethod
    def resolve_usergroup_id(handle: str) -> str:
        _ = handle
        return ""

    @staticmethod
    def auth_test() -> RawAPIDict:
        return {}
