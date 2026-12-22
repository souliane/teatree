"""``SlackBotBackend`` — Slack messaging via the Web API.

Implements :class:`teatree.core.backend_protocols.MessagingBackend`. Outbound posts,
reactions, and user-id resolution use the Web API directly via httpx; inbound
``fetch_mentions`` / ``fetch_reactions`` stream live events through Socket Mode and
are wired up by the ``t3 setup slack-bot`` walkthrough (see docs/blueprint/configuration.md § 10.1).

The Phase 3 surface is intentionally minimal: enough for outbound routing
from the loop's scanners, with the Socket Mode receiver delivering inbound
events into the same backend through a queue managed by Phase 3.6.

Which token an outbound call or a read goes out under is the one policy in
:mod:`teatree.backends.slack.token_policy`; ``conversations.open`` and
``users.lookupByEmail`` always use the bot token.
"""

from collections.abc import Callable
from typing import cast

from teatree.backends.slack import egress
from teatree.backends.slack.dm_history import read_single_message, read_thread_replies
from teatree.backends.slack.http import SlackHttpClient
from teatree.backends.slack.inbound import SlackInbound
from teatree.backends.slack.react_errors import SingleEmojiBodyRefusedError, is_single_emoji_body
from teatree.backends.slack.routing import (
    DmGuard,
    OperatorDmRegistry,
    assert_guarded_dm,
    assert_no_channel_reach,
    assert_owner_call,
    assert_read,
    is_self_dm,
)
from teatree.backends.slack.self_identity import OwnSlackIdentity, resolve_own_identity, strip_self_audio_attachments
from teatree.backends.slack.token_policy import ChannelTokens, SlackOp
from teatree.backends.slack.token_validation import (
    SlackTokenMissingError,
    TokenSlotMismatchError,
    assert_app_token,
    assert_bot_token,
    assert_user_token,
    resolve_user_token_or_degrade,
)
from teatree.backends.slack.voice_classifier import SlackVoiceMismatchError, VoiceTokenGate
from teatree.backends.slack.web_ops import join_conversation as join_slack_conversation
from teatree.backends.slack.web_ops import (
    open_im_channel,
    read_permalink,
    read_unshared_channel,
    run_auth_test_with_app_id,
)
from teatree.backends.slack.web_reads import is_human_user as slack_user_is_human
from teatree.backends.slack.web_reads import read_channel_history, read_channel_history_or_refuse, read_reactions
from teatree.backends.slack.web_reads import resolve_unique_active_user_id as resolve_slack_unique_active_user_id
from teatree.backends.slack.web_reads import resolve_user_id as resolve_slack_user_id
from teatree.backends.slack.web_reads import resolve_usergroup_id as resolve_slack_usergroup_id
from teatree.core.backend_protocols import MessagingReadRefusedError
from teatree.slack_reactors import reacted_by
from teatree.types import ChannelReadRefusedError, RawAPIDict

__all__ = [
    "SingleEmojiBodyRefusedError",
    "SlackBotBackend",
    "SlackOp",
    "SlackVoiceMismatchError",
    "TokenSlotMismatchError",
]


type SlackPayload = dict[str, object]


# ast-grep-ignore: ac-django-no-complexity-suppressions
class SlackBotBackend:  # noqa: PLR0904 — method count reflects the MessagingBackend Protocol surface, not poor encapsulation.
    """MessagingBackend backed by a Slack bot token, optionally with a user token.

    ``bot_token`` (``xoxb-…``) authorises Web API calls for DMs, posts, and
    bot-scoped lookups.
    ``app_token`` (``xapp-…``) authorises Socket Mode and is consumed by the
    Phase 3.6 walkthrough — kept on the instance so the bot starter can pick
    it up without a second config read.
    ``user_token`` (``xoxp-…``) authorises every outbound call (posts and
    reactions) in Slack-Connect externally-shared channels where the bot
    token is rejected by the workspace restriction policy.  When unset,
    every call falls back to the bot token.
    ``user_id`` is the Slack user id of the human the bot speaks for; scanners
    use it to filter @mentions targeted at that user.

    ``degrade_bad_user_token`` makes a prefix-mismatched ``user_token``
    degrade to bot-only (treated as absent, with a one-time WARNING)
    instead of raising. The loop construction paths set it so a Slack-only
    credential typo never wedges merges, CI, or PR sweeps; the explicit
    setup/provision path leaves it ``False`` so a wrong paste errors loudly.
    """

    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def __init__(  # noqa: PLR0913 — Slack credential facade; each kwarg is a distinct documented token/identity/config slot, not an internal design smell.
        self,
        *,
        bot_token: str = "",
        app_token: str = "",
        user_token: str = "",
        user_id: str = "",
        dm_channel_id: str = "",
        degrade_bad_user_token: bool = False,
        owner_dm_only: bool = False,
        pinned_to_owner: bool = False,
    ) -> None:
        # Construction-chokepoint prefix validation (review item 5):
        # bot/app strict; user token degrades per ``degrade_bad_user_token``.
        assert_bot_token(bot_token)
        if degrade_bad_user_token:
            user_token = resolve_user_token_or_degrade(user_token)
        else:
            assert_user_token(user_token)
        assert_app_token(app_token)
        self._bot_token = bot_token
        self._app_token = app_token
        self._user_token = user_token
        self._user_id = user_id
        # Pre-provisioned IM channel id. When a per-overlay bot is
        # registered through ``t3 setup``, the setup-time provisioner calls
        # ``conversations.open`` once and persists the resulting channel id
        # in the DB ``overlays`` registry under the overlay's ``slack_dm_channel_id`` field.
        # Threading it here short-circuits every subsequent ``open_dm(user_id)``
        # for the configured user so DMs route through this bot's IM rather
        # than failing ``channel_not_found`` (which previously caused silent
        # fallback through whichever bot already had an IM with the user —
        # the per-overlay attribution leak the issue reports).
        self._dm_channel_id = dm_channel_id
        # dm_only profile: refuse every outbound but the owner's own DM (enforced
        # at the ``_channel_token`` / ``_route_token`` funnels and in ``_post``).
        self._owner_dm_only = owner_dm_only or pinned_to_owner
        # The deployment's owner-DM pin: no operator DM and only the owner's input, on top of the dm_only rules.
        self._pinned_to_owner = pinned_to_owner
        # The owner IM ``conversations.open`` returned, so the guard accepts it where no DM channel id is configured.
        self._owner_im = ""
        self._operator_dms = OperatorDmRegistry()
        self._http = SlackHttpClient()
        # Voice/token gate.
        self._voice_gate = VoiceTokenGate(dm_channel_id=dm_channel_id)
        # The bot's own (user_id, bot_id) identity, resolved once via
        # ``auth.test``. The single bot-identity cache the backend reads for
        # the DM self-drop and the own-TTS-audio strip. ``False``
        # is the resolved-to-unknown sentinel so a failed probe is not re-run
        # every read; an unresolved identity fails open (no strip).
        self._cached_own_identity: OwnSlackIdentity | bool | None = None
        self._bot_app_ids: dict[str, str] = {}
        self._tokens = ChannelTokens(bot=bot_token, user=user_token)
        # Inbound queues populated by the Phase 3.6 Socket Mode receiver. Each
        # tick the loop scanners read them via ``fetch_mentions`` /
        # ``fetch_reactions``; the receiver calls ``inbound.enqueue_mention`` /
        # ``inbound.enqueue_reaction``. Reads are non-destructive within a
        # tick so the scanners that share one backend each see the same
        # batch.
        self._inbound = SlackInbound()

    @property
    def app_token(self) -> str:
        return self._app_token

    @property
    def user_id(self) -> str:
        return self._user_id

    @property
    def user_token(self) -> str:
        return self._user_token

    @property
    def owner_dm_only(self) -> bool:
        return self._owner_dm_only

    @property
    def pinned_to_owner(self) -> bool:
        return self._pinned_to_owner

    @property
    def owner_dm_channel(self) -> str:
        """The configured id of the owner's DM with the bot: the one conversation a dm_only bot takes input from."""
        return self._dm_channel_id

    def resolve_channel_token(self, channel: str) -> str:
        """The token an outbound post to *channel* would use.

        Public accessor over the single token-selection policy so the
        review-request dedup guard reads channel history with the exact
        token the post will use — read-token == post-token. The guard's
        live read is *taken as the post*, so it routes under
        ``SlackOp.WRITE``: a Connect channel rejects the bot token for
        both posting and reading, so the dedup read must use whatever the
        post will (the user ``xoxp`` on a Connect / ambiguous channel),
        not fail safe to a bot token the channel rejects. Connect
        membership is probed once (cached) only when both credentials
        exist, identical to ``post_message``'s routing.
        """
        return self._channel_token(channel, op=SlackOp.WRITE)

    @property
    def inbound(self) -> SlackInbound:
        """Socket Mode ingestion surface.

        The receiver pushes events via ``inbound.enqueue_mention`` /
        ``enqueue_reaction``; ``fetch_mentions`` / ``fetch_reactions`` read the
        per-tick batches back.
        """
        return self._inbound

    def _post(
        self,
        method: str,
        payload: SlackPayload,
        *,
        token: str = "",
        idempotent: bool = True,
    ) -> RawAPIDict:
        """POST *method* through the bounded-retry transport.

        ``idempotent`` gates the response-phase retry. A non-idempotent
        ``chat.postMessage`` (``idempotent=False``) is never replayed on a
        response-phase failure — a ``ReadTimeout`` after the request reached
        Slack may mean it already posted. Replayable calls (``reactions.add``'s
        ``already_reacted`` no-op, ``auth.test``, ``conversations.*`` lookups)
        keep the ``True`` default.

        The body goes out as written: Slack wraps a paragraph to the reader's window by itself.

        A dm_only backend lets the bot token write only into the owner's own DM (default deny on the method and the
        destination); the person's own token goes on to the on-behalf gate but never joins a channel.
        """
        if method in {"chat.postMessage", "chat.update", "reactions.add"}:
            self._remember_operator_dm(str(payload.get("channel") or ""))
        auth = token or self._bot_token
        if auth == self._bot_token:
            assert_owner_call(method, payload, guard=self._dm_guard)
        else:
            assert_no_channel_reach(method, payload, guard=self._dm_guard)
        if not auth:
            return {}
        return self._http.post(method, token=auth, json=payload, idempotent=idempotent)

    def get(self, method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
        auth = token or self._reading_token(str(params.get("channel") or ""))
        if not auth:
            raise SlackTokenMissingError(method)
        assert_read(method, guard=self._dm_guard)
        return self._http.get(method, token=auth, params=params)

    def _reading_token(self, channel: str) -> str:
        if channel and self._tokens.person_stands_in(self._dm_guard):
            return self._route_token(channel)
        return self._tokens.default

    def is_internal_channel(self, channel: str) -> bool:
        return read_unshared_channel(self.get, channel)

    def _channel_token(self, channel: str, *, op: SlackOp) -> str:
        """The token an outbound *op* against *channel* goes out under; the owner-DM guard runs first."""
        self._remember_operator_dm(channel)
        assert_guarded_dm(channel, guard=self._dm_guard)
        return self._tokens.for_channel(channel, op=op, guard=self._dm_guard, read=self.get)

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        """Return queued Socket Mode mentions in order, non-destructively.

        ``since`` is accepted for protocol compatibility but ignored — the
        Socket Mode receiver delivers events in real time, so the queue
        only ever holds events that arrived after the previous tick. The
        read is a snapshot so every scanner sharing this backend sees the
        same batch within a tick, frozen at the first snapshot; the buffer
        rolls on the next ``inbound.begin_tick``.
        """
        _ = since
        return self._inbound.snapshot_mentions()

    def fetch_reactions(self, *, since: str = "") -> list[RawAPIDict]:
        """Return queued Socket Mode ``reaction_added`` events, non-destructively.

        ``since`` is accepted for protocol compatibility but ignored — the
        Socket Mode receiver delivers events in real time so the queue
        only holds events that arrived after the previous tick. The read is
        a snapshot so ``SlackReviewIntentScanner`` and ``RedCardScanner``
        each see the same batch within a tick rather than the first one
        draining it; the buffer rolls on the next ``inbound.begin_tick``.
        """
        _ = since
        return self._inbound.snapshot_reactions()

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        """Fetch a single message by ``(channel, ts)``.

        A refused or incomplete read raises. A confirmed absence returns ``{}``.
        """
        message = read_single_message(get=self.get, channel=channel, ts=ts)
        if not message:
            return {}
        [stripped] = self._strip_own_tts_audio([message])
        return stripped

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        """Return every message in the thread rooted at ``thread_ts``; a refused read raises.

        Keyed on the thread ROOT, where a reply re-parents. Read body and the
        user-token retry live in :mod:`~teatree.backends.slack.dm_history`.
        """
        replies = read_thread_replies(get=self.get, channel=channel, thread_ts=thread_ts, user_token=self._user_token)
        return self._strip_own_tts_audio(replies)

    def fetch_channel_history(self, *, channel: str, limit: int = 50) -> list[RawAPIDict]:
        """Return the most recent *limit* messages in *channel*.

        Used by :class:`SlackBroadcastsScanner` to poll review-broadcast
        channels for MR URLs. This is a "read taken as the post" — the
        scanner will later react on these messages — so it routes
        through ``_channel_token`` with :attr:`SlackOp.WRITE`. On a
        Slack-Connect channel the bot token is rejected for *both*
        history reads and reactions with
        ``mcp_externally_shared_channel_restricted``; the WRITE op
        falls toward the user ``xoxp`` token in the ambiguous case
        (``conversations.info`` itself fails because the bot has no
        access to the Connect channel) and uses ``xoxp`` for confirmed
        ext-shared channels, matching the token ``post_message`` /
        ``react`` will go out under. A bot-token history read on a
        Connect channel returns empty, which would silently drop every
        broadcast — using the WRITE op keeps read-token == post-token,
        the load-bearing invariant. Falls back to ``[]`` on
        any non-ok response so one slow channel never breaks the scan
        loop. ``channel`` is stamped on each message. A dm_only bot posts
        in no channel, so there it only reads, as the person.
        """
        if not channel:
            return []
        token = self._reading_token(channel) if self._owner_dm_only else self._channel_token(channel, op=SlackOp.WRITE)
        messages = read_channel_history(get=self.get, channel=channel, token=token, limit=limit)
        return self._strip_own_tts_audio(messages)

    def fetch_channel_history_or_refuse(self, *, channel: str, limit: int = 50) -> list[RawAPIDict]:
        """Like :meth:`fetch_channel_history` but raises :class:`ChannelReadRefusedError`.

        A viewing read under :attr:`SlackOp.READ`: with both tokens, non-DMs use
        the user; DMs start with the bot and may retry as the user.
        A refused read stays loud.
        """
        if not channel:
            raise ChannelReadRefusedError(channel, "empty_channel_argument")
        token = self._channel_token(channel, op=SlackOp.READ)
        messages = read_channel_history_or_refuse(
            get=self.get, channel=channel, token=token, user_token=self._user_token, limit=limit
        )
        return self._strip_own_tts_audio(messages)

    def _own_identity(self) -> OwnSlackIdentity | None:
        """The bot's own ``(user_id, bot_id)``, resolved once via ``auth.test``.

        The single bot-identity resolver for the backend: the
        own-TTS-audio strip (``_strip_own_tts_audio``) reads it, so the bot's
        identity costs at most one ``auth.test`` call per backend. ``False`` is the
        resolved-to-unknown sentinel so a failed probe is not re-run every
        read; an unresolved identity fails open.
        """
        if self._cached_own_identity is None:
            self._cached_own_identity = resolve_own_identity(self) or False
        resolved = self._cached_own_identity
        return resolved if isinstance(resolved, OwnSlackIdentity) else None

    def _strip_own_tts_audio(self, messages: list[RawAPIDict]) -> list[RawAPIDict]:
        """Drop the bot's OWN TTS audio attachment from every read message.

        The single Slack-read chokepoint: every ``conversations.*`` read the
        backend surfaces passes through here so the loop never re-ingests a
        spoken copy of text the bot already wrote. User-authored audio (voice
        notes) is preserved — :func:`strip_self_audio_attachments` only strips
        attachments on the bot's own messages.
        """
        return strip_self_audio_attachments(messages, self._own_identity())

    def auth_test(self) -> RawAPIDict:
        """Return the ``auth.test`` body with granted scopes and the bot's ``app_id``; ``{}`` with no bot token."""
        if not self._bot_token:
            return {}
        return run_auth_test_with_app_id(self._http, self._bot_token, self.get, self._bot_app_ids)

    def post_message(
        self,
        *,
        channel: str,
        text: str,
        thread_ts: str = "",
        blocks: list[RawAPIDict] | None = None,
    ) -> RawAPIDict:
        # Refused before ``_channel_token``, which can fire a live Connect probe.
        if is_single_emoji_body(text):
            raise SingleEmojiBodyRefusedError(text)
        return egress.publish(
            self._post,
            token=self._channel_token(channel, op=SlackOp.WRITE),
            voice_gate=self._voice_gate,
            message=egress.ChatMessage(channel=channel, text=text, thread_ts=thread_ts, blocks=blocks),
        )

    @property
    def _guard_dm(self) -> str:
        return self._dm_channel_id or self._owner_im

    @property
    def _dm_guard(self) -> DmGuard:
        return DmGuard(self._owner_dm_only, self._guard_dm, self._user_id, self._operator_dms)

    def allow_operator_dms(self, resolver: Callable[[], frozenset[str]]) -> None:
        """A bot pinned to its owner registers no operator, so its owner alone is reached."""
        if not self._pinned_to_owner:
            self._operator_dms.configure(resolver)

    def update_message(self, *, channel: str, ts: str, text: str, blocks: list[RawAPIDict]) -> RawAPIDict:
        """Replace a message the bot posted; its blocks are required (Slack keeps the old ones when omitted)."""
        if self._owner_dm_only and not self._guard_dm:
            self.open_dm(self._user_id)
        return egress.update(
            self._post,
            token=self._channel_token(channel, op=SlackOp.WRITE),
            message=egress.ChatUpdate(channel=channel, ts=ts, text=text, blocks=blocks),
        )

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        # A reply is a post threaded under ``ts`` — one payload/guard path, not two.
        return self.post_message(channel=channel, text=text, thread_ts=ts)

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        return egress.add_reaction(
            self._post,
            self.get,
            target=self._reaction_target(
                channel, ts, self._channel_token(channel, op=SlackOp.WRITE) or self._bot_token
            ),
            emoji=emoji,
        )

    def _reaction_target(self, channel: str, ts: str, token: str) -> egress.ReactionTarget:
        identity = self._own_identity()
        own_ids = frozenset(sid for sid in (self._user_id, identity.user_id if identity else "") if sid)
        return egress.ReactionTarget(channel=channel, ts=ts, token=token, own_ids=own_ids, owner_id=self._user_id)

    def _is_self_dm(self, channel: str) -> bool:
        """True when *channel* is the configured user's own DM."""
        return is_self_dm(channel, dm_channel_id=self._dm_channel_id, user_id=self._user_id)

    def _route_token(self, channel: str) -> str:
        """Choose the bot for owner/operator DMs and the user token for other destinations.

        The destination check applies to the bot token only: the person's own token goes on to the on-behalf gate.
        """
        self._remember_operator_dm(channel)
        token = self._tokens.routed(channel, guard=self._dm_guard)
        if token == self._bot_token:
            assert_guarded_dm(channel, guard=self._dm_guard)
        return token

    def routed_token(self, channel: str, *, as_bot: bool) -> str:
        """The destination check always runs first when the bot's token goes out, selected or forced by *as_bot*."""
        token = self._route_token(channel)
        if as_bot:
            assert_guarded_dm(channel, guard=self._dm_guard)
            return self._bot_token
        return token

    def routed_as_bot(self, channel: str, *, as_bot: bool) -> bool:
        """Whether ``post_routed`` / ``react_routed`` go out under the bot token the router selected."""
        return as_bot or self._tokens.routed(channel, guard=self._dm_guard) == self._bot_token

    def route_token(self, channel: str) -> str:
        """Public accessor over the destination router (owner/operator DM→bot, else→xoxp).

        The classifier ``post_routed`` / ``react_routed`` and
        :class:`~teatree.core.on_behalf_egress.OnBehalfSlackEgress` consult to choose
        the outbound token by destination. Distinct from :meth:`resolve_channel_token`,
        the Connect-membership policy that cannot tell the owner's own DM from a
        colleague's.
        """
        return self._route_token(channel)

    def post_routed(
        self,
        *,
        channel: str,
        text: str,
        thread_ts: str = "",
        as_bot: bool = False,
        blocks: list[RawAPIDict] | None = None,
    ) -> RawAPIDict:
        """Post to *channel*, token chosen by destination.

        The bot is NOT in the user's own IM — `open_dm` resolved that under the user's
        token — so posting there answers `channel_not_found`. Addressing the user id makes
        Slack use the bot↔user IM, where every other bot DM lands. Posts only: a reaction's
        `ts` names a message in ONE conversation. *as_bot* posts under the bot whatever the destination.
        """
        token = self.routed_token(channel, as_bot=as_bot)
        to_self = bool(token) and token == self._bot_token and self._user_id and self._is_self_dm(channel)
        return egress.publish_routed(
            self._post,
            token=token,
            message=egress.ChatMessage(
                channel=self._user_id if to_self else channel, text=text, thread_ts=thread_ts, blocks=blocks
            ),
        )

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        """Add a reaction to *channel*'s message, token chosen by destination unless *as_bot*."""
        target = self._reaction_target(channel, ts, self.routed_token(channel, as_bot=as_bot))
        return egress.add_reaction(self._post, self.get, target=target, emoji=emoji)

    def is_own_message(self, message: RawAPIDict) -> bool:
        identity = self._own_identity()
        return identity is not None and identity.authored(message)

    def own_reactions_as_bot(self, channel: str) -> bool:
        """Whether the factory's own reactions on *channel* go on, are read back and come off under the bot token."""
        return not self._tokens.person_stands_in(self._dm_guard) or self.routed_as_bot(channel, as_bot=False)

    def has_own_reaction(self, message: RawAPIDict, emoji: str) -> bool:
        identity = self._own_identity()
        person = self._user_id if self._tokens.person_stands_in(self._dm_guard) else ""
        return (identity is not None and identity.reacted(message, emoji)) or reacted_by(message, emoji, (person,))

    def reacted_message(self, *, channel: str, ts: str) -> RawAPIDict:
        """The message with its reactions as the factory's own reactions read them; a refused read raises."""
        body = egress.read_reactions(self.get, token=self._own_reaction_token(channel), channel=channel, ts=ts)
        if not body.get("ok"):
            method, error = "reactions.get", str(body.get("error") or "no_answer")
            raise MessagingReadRefusedError(method, f"{channel}/{ts}", error)
        return cast("RawAPIDict", body.get("message") or {})

    def remove_own_reaction_routed(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        token = self._own_reaction_token(channel)
        return egress.remove_reaction(self._post, token=token, channel=channel, ts=ts, emoji=emoji)

    def _own_reaction_token(self, channel: str) -> str:
        return self.routed_token(channel, as_bot=self.own_reactions_as_bot(channel))

    def change_own_routed(
        self, *, channel: str, ts: str, text: str | None, blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict:
        """Edit (*text*, *blocks*) or delete (``None``) the bot's own message under the bot token, destination first."""
        token = self.routed_token(channel, as_bot=True)
        if text is None:
            return egress.delete_message(self._post, token=token, channel=channel, ts=ts)
        if blocks:
            update = egress.ChatUpdate(channel=channel, ts=ts, text=text, blocks=blocks)
            return egress.update(self._post, token=token, message=update)
        return egress.update_text(self._post, token=token, channel=channel, ts=ts, text=text)

    def open_dm(self, user_id: str) -> str:
        """Return the IM channel id for *user_id*; short-circuit to the cached id when set."""
        if user_id and user_id == self._user_id and self._dm_channel_id:
            return self._dm_channel_id
        channel = open_im_channel(self._post, user_id)
        if self._owner_dm_only and user_id == self._user_id:
            self._owner_im = channel
        self._operator_dms.remember(user_id, channel)
        return channel

    def _remember_operator_dm(self, channel: str) -> None:
        if self._owner_dm_only:
            self._operator_dms.remember_verified_channel(
                channel, owner_channel=self._guard_dm, read_info=self.get, token=self._bot_token
            )

    def join_conversation(self, channel: str) -> RawAPIDict:
        """Join the bot to a public channel via ``conversations.join`` (bot token)."""
        return join_slack_conversation(self._post, channel)

    def get_permalink(self, *, channel: str, ts: str) -> str:
        """Return the archive permalink for ``(channel, ts)`` or ``""``."""
        return read_permalink(self.get, channel, ts)

    def get_reactions(self, *, channel: str, ts: str) -> list[str]:
        """Return the emoji names currently set on a message."""
        return read_reactions(
            get=self.get,
            channel=channel,
            ts=ts,
            token=self._channel_token(channel, op=SlackOp.WRITE),
        )

    def resolve_user_id(self, handle: str) -> str:
        """Look up a Slack user id from a handle (``@alice`` or ``alice``)."""
        return resolve_slack_user_id(get=self.get, handle=handle)

    def resolve_unique_active_user_id(self, handle: str) -> str:
        return resolve_slack_unique_active_user_id(get=self.get, handle=handle)

    def is_human_user(self, user_id: str) -> bool:
        return slack_user_is_human(get=self.get, user_id=user_id)

    def resolve_usergroup_id(self, handle: str) -> str:
        return resolve_slack_usergroup_id(get=self.get, handle=handle)
