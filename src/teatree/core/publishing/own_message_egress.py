"""Edit, delete or un-react what the factory itself put on Slack: read back, refuse anything else, gate, audit.

The author comes from Slack, never from the caller. A message is touched only when the bot's identity (``auth.test``)
matches its ``user`` or ``bot_id`` and its request belongs to the authenticated operator.
A parent with human replies is kept. The change then runs
the sequence ``react`` runs — send-proxy, posture gate, wire call under the bot token — with the old text written to
the audit ledger first, because the text is the undo.

A sibling of :mod:`teatree.core.on_behalf_egress` rather than part of it, so the cold worker tick never loads it.
"""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from teatree.core.answering.card_authority import asked_for_by
from teatree.core.backend_protocols import MessagingReadRefusedError
from teatree.core.egress_transport import EgressKind, run_egress_transport
from teatree.core.models import (
    OperatorIdentity,
    OutboundClaim,
    ReviewRequestPost,
    ScannedBroadcast,
    SessionCommand,
    Task,
    ThreadBinding,
)
from teatree.core.models.operator_identity import current_identity
from teatree.core.on_behalf_egress import (
    OnBehalfSlackEgress,
    _colleague_post,
    _publish_or_rollback,
    _PublishDidNotLandError,
    _route_colleague_send,
)
from teatree.core.on_behalf_gate_recorded import require_on_behalf_approval
from teatree.core.publishing.egress_observer import EgressDestination, report_egress, reporting_egress_errors
from teatree.core.publishing.own_reactions import OwnReactionBackend
from teatree.core.publishing.slack_blocks import blocks_kwarg
from teatree.core.send_proxy import SendChannel, record_allowed_write
from teatree.on_behalf_gate import OnBehalfContext
from teatree.types import RawAPIDict

CLI_POST_EDIT_ACTION = "cli_post_edit"
_PREVIEW_CHARS = 80


class OwnMessageRefusedError(RuntimeError):
    """The message must be left alone; the text is the plain reason."""


@runtime_checkable
class OwnMessageBackend(Protocol):
    """What only the Slack backend can do: prove authorship and change a message under the bot token."""

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]: ...  # pragma: no branch

    def is_own_message(self, message: RawAPIDict) -> bool: ...  # pragma: no branch

    def change_own_routed(  # pragma: no branch
        self, *, channel: str, ts: str, text: str | None, blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict: ...


@dataclass(frozen=True, slots=True)
class OwnMessageRequest:
    """One edit (*new_text*, *new_blocks*) or delete (``None``) of a message, and the gate vocabulary it is under."""

    channel: str
    ts: str
    target: str
    action: str
    thread_ts: str = ""
    new_text: str | None = None
    new_blocks: list[RawAPIDict] | None = None

    @property
    def deleting(self) -> bool:
        return self.new_text is None


@dataclass(frozen=True, slots=True)
class OwnMessage:
    channel: str
    ts: str
    thread_ts: str
    text: str

    @property
    def preview(self) -> str:
        return f"channel={self.channel} ts={self.ts} thread={self.thread_ts or '-'} text={self.text[:_PREVIEW_CHARS]!r}"


@dataclass(frozen=True, slots=True)
class OwnMessageChange:
    message: OwnMessage
    response: RawAPIDict


def _requester() -> str:
    if identity := current_identity():
        return identity
    task = Task.objects.task_of_this_run()
    if task is None:
        return ""
    if command := SessionCommand.latest_live_turn(task):
        return command.verified_requester()
    requester = task.ticket.requested_by
    if sender := task.slack_answer_context().get("user"):
        identity = f"slack:{sender}"
        return identity if not requester or asked_for_by(task.ticket, identity) else ""
    return requester


def _require_same_requester(channel: str, message: RawAPIDict) -> None:
    actor = OperatorIdentity.objects.active().person_key(_requester())
    root = str(message.get("thread_ts") or message.get("ts") or "")
    bindings = ThreadBinding.objects.filter(channel=channel, thread_ts=root).select_related("ticket")
    requesters = {binding.ticket.requested_by for binding in bindings if binding.ticket.requested_by}
    for binding in bindings:
        for task in binding.tasks().select_related("ticket"):
            if task.ticket.requested_by:
                requesters.add(task.ticket.requested_by)
            if sender := task.slack_answer_context().get("user"):
                requesters.add(f"slack:{sender}")
    commands = SessionCommand.objects.filter(answer_channel=channel, answer_thread_ts=root).select_related(
        "task__ticket"
    )
    requesters.update(command.verified_requester() for command in commands)
    owners = {OperatorIdentity.objects.active().person_key(requester) for requester in requesters}
    if not actor or owners != {actor}:
        msg = "the message's request must belong unambiguously to the authenticated user, so nothing was changed"
        raise OwnMessageRefusedError(msg)


def read_own_message(backend: OwnMessageBackend, request: OwnMessageRequest) -> OwnMessage | None:
    channel, ts = request.channel, request.ts
    try:
        thread = backend.fetch_thread_replies(channel=channel, thread_ts=request.thread_ts or ts)
    except MessagingReadRefusedError as refused:
        if refused.proves_deletion:
            return None
        msg = f"could not read message {ts} in {channel} first ({refused.error_code}), so nothing was changed"
        raise OwnMessageRefusedError(msg) from refused
    message = next((candidate for candidate in thread if candidate.get("ts") == ts), None)
    if message is None:
        msg = f"Slack returned no message {ts} in {channel}, so nothing was changed"
        raise OwnMessageRefusedError(msg)
    if not backend.is_own_message(message):
        author = message.get("bot_id") or message.get("user") or "unknown"
        msg = f"message {ts} in {channel} is not provably the factory bot's own (author {author}), so it is left alone"
        raise OwnMessageRefusedError(msg)
    _require_same_requester(channel, message)
    if request.deleting:
        _refuse_a_parent_people_replied_to(message, thread)
    return OwnMessage(channel, ts, str(message.get("thread_ts") or ""), str(message.get("text") or ""))


def _refuse_a_parent_people_replied_to(message: RawAPIDict, thread: list[RawAPIDict]) -> None:
    ts = message["ts"]
    reply_count = message.get("reply_count")
    replies = [reply for reply in thread if reply.get("thread_ts") == ts and reply.get("ts") != ts]
    if isinstance(reply_count, int) and len(replies) < reply_count:
        msg = f"message {ts} is a thread parent whose replies could not be read in full, so it is left alone"
        raise OwnMessageRefusedError(msg)
    if any(not reply.get("bot_id") and reply.get("subtype") != "bot_message" for reply in replies):
        msg = f"message {ts} is a thread parent that still has replies by a human, so it is left alone"
        raise OwnMessageRefusedError(msg)


@dataclass(frozen=True, slots=True)
class OwnReaction:
    channel: str
    ts: str
    emoji: str

    @property
    def preview(self) -> str:
        return f":{self.emoji}: from channel={self.channel} ts={self.ts}"


def holds_own_reaction(backend: OwnReactionBackend, message: RawAPIDict, reaction: OwnReaction) -> bool:
    """The bot's reaction is the factory's own; the person's is only one the ledger records this instance placing."""
    return backend.has_own_reaction(message, reaction.emoji) and (
        backend.own_reactions_as_bot(reaction.channel)
        or OutboundClaim.objects.reaction_placed(channel=reaction.channel, ts=reaction.ts, emoji=reaction.emoji)
    )


def _record_replaced_text(channel: str, ts: str, text: str, action: str) -> None:
    audit = record_allowed_write(item=f"{channel}/{ts}", action=action, channel=SendChannel.SLACK, replaced_text=text)
    if audit is None:
        msg = "the old text could not be recorded, so nothing was changed"
        raise OwnMessageRefusedError(msg)


def review_reaction_source(reaction: OwnReaction) -> ReviewRequestPost | ScannedBroadcast | None:
    return (
        ReviewRequestPost.objects.on_message(reaction.channel, reaction.ts).first()
        or ScannedBroadcast.objects.filter(channel=reaction.channel, slack_ts=reaction.ts).first()
    )


def _require_review_source(source: ReviewRequestPost | ScannedBroadcast, reaction: OwnReaction) -> None:
    if isinstance(source, ReviewRequestPost):
        fields = ("slack_channel_id", "slack_thread_ts", "mr_url")
        destination = source.slack_channel_id, source.slack_thread_ts
        named = bool(source.mr_url)
    elif isinstance(source, ScannedBroadcast):
        fields = ("channel", "slack_ts", "mr_urls")
        destination = source.channel, source.slack_ts
        named = bool(source.mr_urls)
    else:
        msg = "the review reaction has no persisted producer record, so nothing was changed"
        raise OwnMessageRefusedError(msg)
    # Django's model state distinguishes an unsaved object carrying a copied primary key.
    unsaved = source._state.adding  # noqa: SLF001 — Django's model state proves the row was saved.
    recorded = None if unsaved or not source.pk else type(source).objects.filter(pk=source.pk).values(*fields).first()
    if (
        not named
        or destination != (reaction.channel, reaction.ts)
        or recorded != {key: getattr(source, key) for key in fields}
    ):
        msg = "the review reaction's producer record is missing, changed or names another message; nothing was changed"
        raise OwnMessageRefusedError(msg)


def review_request_context(channel: str, ts: str, target: str) -> OnBehalfContext:
    """A reaction on a message we posted a review request in is decided as one on our own merge request."""
    return OnBehalfContext(own_mr=ReviewRequestPost.objects.on_message(channel, ts).exists(), target=target)


class OwnMessageEgress(OnBehalfSlackEgress):
    def _own_backend(self) -> OwnMessageBackend:
        if not isinstance(self._messaging, OwnMessageBackend):
            msg = "this overlay's messaging backend cannot prove who wrote a message, so nothing was changed"
            raise OwnMessageRefusedError(msg)
        return self._messaging

    def inspect_own(self, request: OwnMessageRequest) -> OwnMessage | None:
        return read_own_message(self._own_backend(), request)

    def change_own(self, request: OwnMessageRequest) -> OwnMessageChange | None:
        """Edit or delete the factory bot's own message, read back first, then gated and audited like ``react``.

        ``None`` is Slack saying the message is gone. No receipt DM follows: the caller asked for the change and
        the audit row holds the old text.
        """
        backend = self._own_backend()
        message = read_own_message(backend, request)
        if message is None:
            return None
        target, action, channel = request.target, request.action, message.channel
        location = EgressDestination(channel=channel, thread=message.thread_ts)
        with reporting_egress_errors(target, action, EgressKind.POST, destination=location):
            self_dm = self._is_self_dm(channel)
            text, blocks = request.new_text, request.new_blocks
            if not self_dm:
                routed = _route_colleague_send(
                    _colleague_post(channel, text or "", action=action, target=target).with_blocks(blocks),
                    exact=bool(blocks),
                ).payload
                text = None if text is None else text if blocks else routed

            def publish() -> RawAPIDict:
                _record_replaced_text(message.channel, message.ts, message.text, action)
                return run_egress_transport(
                    target,
                    action,
                    EgressKind.POST,
                    lambda: backend.change_own_routed(
                        channel=channel, ts=message.ts, text=text, **blocks_kwarg(blocks)
                    ),
                )

            if self_dm:
                response = publish()
            else:
                try:
                    response = require_on_behalf_approval(
                        target=target,
                        action=action,
                        context=None,
                        publish=lambda: _publish_or_rollback(publish),
                    )
                except _PublishDidNotLandError as unlanded:
                    response = unlanded.response
            return OwnMessageChange(
                message, report_egress(target, action, EgressKind.POST, response, destination=location)
            )

    def _own_reaction_backend(self) -> OwnReactionBackend:
        if not isinstance(self._messaging, OwnReactionBackend):
            msg = "this overlay's messaging backend cannot prove who reacted, so nothing was changed"
            raise OwnMessageRefusedError(msg)
        return self._messaging

    @staticmethod
    def _reaction_message(backend: OwnReactionBackend, reaction: OwnReaction) -> RawAPIDict:
        try:
            return backend.reacted_message(channel=reaction.channel, ts=reaction.ts)
        except MessagingReadRefusedError as refused:
            msg = f"could not read the reactions on {reaction.ts} in {reaction.channel} ({refused.error_code})"
            raise OwnMessageRefusedError(msg) from refused

    @classmethod
    def _holds_own(cls, backend: OwnReactionBackend, reaction: OwnReaction) -> bool:
        return holds_own_reaction(backend, cls._reaction_message(backend, reaction), reaction)

    def _inspect_reaction(self, reaction: OwnReaction) -> tuple[OwnReactionBackend, RawAPIDict]:
        backend = self._own_reaction_backend()
        message = self._reaction_message(backend, reaction)
        if not holds_own_reaction(backend, message, reaction):
            msg = (
                f":{reaction.emoji}: on {reaction.ts} in {reaction.channel} is not the factory bot's own reaction "
                "nor one this instance placed as the owner, so it is left alone"
            )
            raise OwnMessageRefusedError(msg)
        return backend, message

    def inspect_own_reaction(self, *, channel: str, ts: str, emoji: str) -> OwnReaction:
        reaction = OwnReaction(channel, ts, emoji.strip().strip(":"))
        _, message = self._inspect_reaction(reaction)
        _require_same_requester(channel, message)
        return reaction

    def remove_own_reaction(self, *, channel: str, ts: str, emoji: str, target: str, action: str) -> OwnReaction:
        reaction = OwnReaction(channel, ts, emoji.strip().strip(":"))
        backend, message = self._inspect_reaction(reaction)
        _require_same_requester(channel, message)
        return self._remove_reaction(backend, reaction, target=target, action=action)

    def remove_review_reaction(
        self, source: ReviewRequestPost | ScannedBroadcast, reaction: OwnReaction, *, target: str, action: str
    ) -> OwnReaction:
        _require_review_source(source, reaction)
        backend, _ = self._inspect_reaction(reaction)
        return self._remove_reaction(backend, reaction, target=target, action=action)

    def _remove_reaction(
        self, backend: OwnReactionBackend, reaction: OwnReaction, *, target: str, action: str
    ) -> OwnReaction:
        channel, ts = reaction.channel, reaction.ts
        location = EgressDestination(channel=channel, thread=ts)
        with reporting_egress_errors(target, action, EgressKind.REACTION, destination=location):

            def publish() -> RawAPIDict:
                _record_replaced_text(channel, ts, f":{reaction.emoji}:", action)
                return run_egress_transport(
                    target,
                    action,
                    EgressKind.REACTION,
                    lambda: backend.remove_own_reaction_routed(channel=channel, ts=ts, emoji=reaction.emoji),
                )

            if self._is_self_dm(channel):
                response = publish()
            else:
                _route_colleague_send(_colleague_post(channel, f":{reaction.emoji}:", action=action, target=target))
                try:
                    response = require_on_behalf_approval(
                        target=target,
                        action=action,
                        context=review_request_context(channel, ts, target),
                        publish=lambda: _publish_or_rollback(publish),
                    )
                except _PublishDidNotLandError as unlanded:
                    response = unlanded.response
            report_egress(target, action, EgressKind.REACTION, response, destination=location)
        if self._holds_own(backend, reaction):
            error = response.get("error") or "no error"
            msg = f":{reaction.emoji}: is still on {ts} in {channel} after its removal ({error})"
            raise OwnMessageRefusedError(msg)
        OutboundClaim.objects.mark_reaction_undone(channel=channel, ts=ts, emoji=reaction.emoji, by=action)
        return reaction
