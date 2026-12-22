"""The single deterministic Slack token-selection policy.

Extracted verbatim from ``SlackBotBackend._channel_token``. The policy
is consulted for two operation classes, distinguished by the required
keyword-only ``op``, and it routes reads and writes to *different*
tokens by design.

Reads go out under the USER token. A ``SlackOp.READ`` is a genuine
history/metadata read taken to *view* a channel — the MCP
``slack_channel_history`` tool, an interactive "what's in this channel"
read. The bot token (``xoxb-…``) reads only channels the bot was
invited to, so a bot-token read reports ``[]`` for every channel the
user is in but the bot is not — the agent silently misses the user's
own channels. Routing a general read through the user OAuth token
(``xoxp-…``) makes the agent see exactly the channels and history the
user sees. A DM viewing read starts with the bot and retries a membership refusal
through ``read_with_user_token_fallback`` when a user token is configured.

Writes go out under the interaction token. A ``SlackOp.WRITE`` is a
``chat.postMessage`` / reaction, OR a read taken *as the post* — the
review-request dedup guard reads channel history and must read
with the SAME token its subsequent post/reaction will go out under
(read-token == post-token). That guard passes ``SlackOp.WRITE``, so it
flows the WRITE branch and is unchanged by the read-as-user rule above:
a Connect channel rejects the bot token (``xoxb-…``) with
``mcp_externally_shared_channel_restricted`` for *both* posting and
reading, so a dedup that read under the bot would see an empty history
and never suppress a duplicate. Read-token == post-token stays a
load-bearing correctness invariant on the WRITE path.

The write-side fail-toward-user invariant. On the WRITE path a
confirmed Connect channel routes to the user ``xoxp`` (the bot is
rejected outright), a confirmed internal channel interacts as the bot
``xoxb``, and an *ambiguous* channel (Connect membership could not be
confirmed) fails *toward* the user ``xoxp`` — the only token that can
reach a Connect channel — never silently toward a bot the channel may
reject.

``is_ext_shared`` is tri-state: ``True`` (confirmed externally-shared),
``False`` (confirmed internal), or ``None`` (membership could not be
confirmed — ``conversations.info`` failed). Only the WRITE path
consults ``is_ext_shared``; a READ routes to the user token on any
non-DM channel without probing membership. The single-credential and
DM short-circuits are bit-for-bit unchanged, and the whole
policy activates only when a user token is configured (the
``if not user_token`` short-circuit) — a bot-token-only deployment is
unchanged.
"""

from dataclasses import dataclass, field
from enum import Enum

from teatree.backends.slack.routing import DmGuard, select_routed_token
from teatree.backends.slack.web_ops import Getter, read_ext_shared


class SlackOp(Enum):
    """The operation class an outbound token request is for.

    ``READ`` is a genuine history / metadata read taken to *view* a
    channel (routed to the user token so the agent sees what the user
    sees); ``WRITE`` is a post, reaction, or a read taken *as the post*
    (the dedup guard — routed to the interaction token).
    """

    READ = "read"
    WRITE = "write"


def default_token(*, bot_token: str, user_token: str) -> str:
    """The credential a call with no channel to route by uses: the bot, else the user's own."""
    return bot_token or user_token


def channel_token(
    channel: str,
    *,
    bot_token: str,
    user_token: str,
    is_ext_shared: bool | None,
    op: SlackOp,
) -> str:
    """The token authorising an outbound call to (or a history read of) *channel*.

    No user (``xoxp``) token configured -> bot token (the legacy
    single-credential case; nothing to route to — the whole read-as-user
    policy activates only once a user token exists).

    No bot token configured -> user token. There is no second credential
    to probe Connect membership with, and the user-token-only deployment
    intends every call to go out under the user's identity anyway.

    A DM channel (id starts with ``D``) -> bot token. A viewing history read
    retries a membership refusal as the user via ``read_with_user_token_fallback``;
    DM posts still use the bot to avoid impersonating the user.

    A ``SlackOp.READ`` on any non-DM channel -> user token. A general
    history/metadata read routes through the user's identity so the
    agent sees exactly the channels and history the user sees — the bot
    token reads only the channels the bot was invited to.

    The remaining cases are all WRITE (a post, a reaction, or a read
    taken *as the post* — the dedup guard):

    A *confirmed* Slack-Connect externally-shared channel
    (``is_ext_shared is True``) -> user token. The bot token is rejected
    there with ``mcp_externally_shared_channel_restricted``; the user's
    ``xoxp`` is a member of the shared channel and can post and read.

    A *confirmed* ordinary internal channel (``is_ext_shared is False``)
    -> bot token — interact as the bot.

    An *ambiguous* channel (``is_ext_shared is None`` — Connect
    membership could not be confirmed) -> user token. A silent bot-token
    write to a Connect channel is rejected and the write is
    dropped, so an ambiguous write fails *toward* the user ``xoxp`` — the
    only token that can reach a Connect channel.
    """
    if not user_token:
        return bot_token
    if not bot_token:
        return user_token
    if channel.startswith("D"):
        return bot_token
    if op is SlackOp.READ:
        return user_token
    # WRITE: only a confirmed-internal channel interacts as the bot; a confirmed
    # Connect (True) or an unconfirmed (None) channel fails toward the user xoxp —
    # the only token that can reach a Connect channel the bot would be rejected on.
    return bot_token if is_ext_shared is False else user_token


@dataclass(slots=True)
class ChannelTokens:
    """The two credentials of one ``SlackBotBackend`` and the choice between them for a destination."""

    bot: str
    user: str
    #: Per-channel Slack-Connect membership; only a confirmed answer is kept.
    ext_shared: dict[str, bool] = field(default_factory=dict)

    @property
    def default(self) -> str:
        return default_token(bot_token=self.bot, user_token=self.user)

    def is_ext_shared(self, channel: str, read: Getter) -> bool | None:
        cached = self.ext_shared.get(channel)
        if cached is None and (cached := read_ext_shared(read, channel)) is not None:
            self.ext_shared[channel] = cached
        return cached

    def for_channel(self, channel: str, *, op: SlackOp, guard: DmGuard, read: Getter) -> str:
        """The token authorising an outbound *op* against *channel*, once the owner-DM guard has passed.

        Consulted by every outbound surface (``post_message`` / ``post_reply`` / ``react`` / ``get_reactions``,
        all ``SlackOp.WRITE``) and by the genuine-viewing ``fetch_channel_history_or_refuse`` (``SlackOp.READ``),
        and, through ``resolve_channel_token``, by the review-request dedup guard's read-as-the-post (read-token ==
        post-token). Connect membership is probed only for a WRITE with both credentials (single-token / DM
        short-circuit first). A ``READ`` routes to the user token on any non-DM channel without probing: the bot
        ``conversations.info`` call would be wasted, and a transport failure on it would spuriously abort a read the
        user token could serve.
        """
        if guard.restricted and self.bot:
            return self.bot  # the guard has left only the owner's own DM, which the bot alone reaches
        if op is SlackOp.WRITE and channel.startswith("U") and channel in guard.operators.snapshot().user_ids:
            return self.bot
        probe = self.user and self.bot and not channel.startswith("D") and op is SlackOp.WRITE
        return channel_token(
            channel,
            bot_token=self.bot,
            user_token=self.user,
            is_ext_shared=self.is_ext_shared(channel, read) if probe else False,
            op=op,
        )

    def routed(self, channel: str, *, guard: DmGuard) -> str:
        return select_routed_token(channel, guard=guard, bot_token=self.bot, user_token=self.user)

    def person_stands_in(self, guard: DmGuard) -> bool:
        """A dm_only bot sits in no colleague channel, so the person's own token reads and reacts there for it."""
        return guard.restricted and bool(self.user)
