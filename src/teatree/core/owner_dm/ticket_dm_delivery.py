import logging
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from html import escape

from django.db import transaction
from django.db.models import F

from teatree.core.backend_protocols import MessagingBackend, MessagingReadRefusedError
from teatree.core.forge_url import is_forge_url
from teatree.core.modelkit.ticket_card_title import shown_ticket_title
from teatree.core.models import ThreadBinding, Ticket, TicketDmPost, TicketDmThread
from teatree.core.notify import _operator_proxy_gate, post_dm_message
from teatree.core.notify_targets import Addressee
from teatree.core.notify_types import NotifyOutcome
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TicketDmRequest:
    backend: MessagingBackend
    addressee: Addressee
    text: str
    blocks: list[RawAPIDict] | None
    ticket_id: int
    deliver: Callable[..., tuple[str, str, str]]
    question_id: int | None = None
    fallback_thread_ts: str = ""


def root_is_deleted(backend: MessagingBackend, channel: str, root_ts: str) -> bool:
    try:
        messages = backend.fetch_thread_replies(channel=channel, thread_ts=root_ts)
    except MessagingReadRefusedError as exc:
        return exc.proves_deletion
    except (OSError, RuntimeError, ValueError):
        return False
    root = next((message for message in messages if str(message.get("ts", "")) == root_ts), None)
    return bool(root and root.get("subtype") == "tombstone")


def _linked_title(ticket: Ticket) -> str:
    title = escape(shown_ticket_title(ticket.card_description, ticket.extra, url=ticket.issue_url), quote=False)
    if not ticket.issue_url:
        return title
    ref = escape(ticket.repo_namespaced_key or f"ticket-{ticket.pk}", quote=False)
    return f"<{ticket.issue_url}|{ref}> {title}".strip()


def _retire(thread: TicketDmThread) -> None:
    TicketDmThread.objects.filter(pk=thread.pk, root_ts=thread.root_ts).update(
        root_ts="", generation=F("generation") + 1
    )


def _record_root(thread: TicketDmThread, ticket: Ticket, channel: str, question_id: int | None = None) -> None:
    ThreadBinding.bind(ticket=ticket, channel=channel, thread_ts=thread.root_ts)
    TicketDmPost.objects.get_or_create(
        channel=channel,
        slack_ts=thread.root_ts,
        defaults={"thread": thread, "generation": thread.generation, "question_id": question_id},
    )


@dataclass(slots=True)
class _RootSend:
    request: TicketDmRequest
    ticket: Ticket
    stack: ExitStack
    thread: TicketDmThread | None = None
    first_send: bool = False

    def root_for_channel(self, channel: str) -> str:
        self.thread, _ = TicketDmThread.objects.get_or_create(ticket=self.ticket)
        if (
            self.thread.channel == channel
            and self.thread.root_ts
            and root_is_deleted(self.request.backend, channel, self.thread.root_ts)
        ):
            _retire(self.thread)
            self.thread.refresh_from_db()
        if self.thread.channel == channel and self.thread.root_ts:
            _record_root(self.thread, self.ticket, channel)
            return self.thread.root_ts
        self.stack.enter_context(transaction.atomic())
        # no_key: the winner records the root post after committing, and that insert's key check must not wait here.
        self.thread = TicketDmThread.objects.select_for_update(no_key=True).get(  # select-for-update: caller-atomic
            ticket=self.ticket
        )
        if self.thread.channel and self.thread.channel != channel:
            TicketDmThread.objects.filter(pk=self.thread.pk).update(
                channel=channel, root_ts="", generation=F("generation") + 1
            )
            self.thread.refresh_from_db()
        self.first_send = not bool(self.thread.root_ts)
        if not self.first_send:
            _record_root(self.thread, self.ticket, channel)
        return self.thread.root_ts


@dataclass(frozen=True, slots=True)
class _TitleOnFirstPost:
    backend: MessagingBackend
    send: _RootSend

    def __getattr__(self, name: str) -> object:
        return getattr(self.backend, name)

    def _recipient_refusal(self, text: str, blocks: list[RawAPIDict] | None) -> NotifyOutcome | None:
        addressee = self.send.request.addressee
        if addressee.is_owner:
            return None
        return _operator_proxy_gate(text, blocks, None, addressee)

    # The transport takes the root lock just before it posts, so only here is a first send known.
    def post_message(
        self, *, channel: str, text: str, thread_ts: str, blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict:
        if self.send.first_send:
            title = _linked_title(self.send.ticket)
            text = f"{title}\n{text}"
            if blocks is not None:
                blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": title}}, *blocks]
            if refusal := self._recipient_refusal(text, blocks):
                return {"ok": False, "error": refusal.error}
        return post_dm_message(self.backend, channel=channel, text=text, thread_ts=thread_ts, blocks=blocks)


def _owns_a_dm_thread(ticket: Ticket) -> bool:
    """A tracked work item gets its own DM thread; a conversation row (the coordinator's included) never does."""
    if ticket.is_conversation():
        return False
    if ticket.issue_url:
        return is_forge_url(ticket.issue_url)
    return bool(shown_ticket_title(ticket.card_description, ticket.extra))


def deliver_ticket_dm(request: TicketDmRequest) -> tuple[str, str, str]:
    ticket = Ticket.objects.filter(pk=request.ticket_id).first()
    if ticket is None or not _owns_a_dm_thread(ticket):
        return request.deliver(
            request.backend,
            user_id=request.addressee.user_id,
            text=request.text,
            blocks=request.blocks,
            thread_ts=request.fallback_thread_ts,
        )
    with ExitStack() as stack:
        send = _RootSend(request, ticket, stack)
        channel, posted_ts, failure = request.deliver(
            _TitleOnFirstPost(request.backend, send),
            user_id=request.addressee.user_id,
            text=request.text,
            blocks=request.blocks,
            thread_ts=send.root_for_channel,
        )
        thread = send.thread
        if failure:
            if (
                thread is not None
                and thread.root_ts
                and root_is_deleted(request.backend, thread.channel, thread.root_ts)
            ):
                _retire(thread)
            return channel, posted_ts, failure
        if thread is None:
            return channel, posted_ts, ""
        try:
            if send.first_send:
                thread.channel = channel
                thread.root_ts = posted_ts
                thread.save(update_fields=["channel", "root_ts"])
                stack.close()
                _record_root(thread, ticket, channel, request.question_id)
            else:
                TicketDmPost.objects.get_or_create(
                    channel=channel,
                    slack_ts=posted_ts,
                    defaults={"thread": thread, "generation": thread.generation, "question_id": request.question_id},
                )
        except Exception:
            logger.exception(
                "ticket DM bookkeeping failed after delivery: ticket=%s channel=%s ts=%s",
                ticket.pk,
                channel,
                posted_ts,
            )
        return channel, posted_ts, ""


def record_ticket_thread_post(channel: str, root_ts: str, post_ts: str) -> None:
    if not post_ts:
        return
    thread = TicketDmThread.objects.filter(channel=channel, root_ts=root_ts).first()
    if thread is not None:
        TicketDmPost.objects.get_or_create(
            channel=channel,
            slack_ts=post_ts,
            defaults={"thread": thread, "generation": thread.generation},
        )


def record_ticket_thread_post_after_delivery(
    *, channel: str, thread_ts: str, posted_ts: str, idempotency_key: str
) -> None:
    try:
        record_ticket_thread_post(channel, thread_ts, posted_ts)
    except Exception:
        logger.exception("ticket DM reply tracking failed after delivery: key=%s", idempotency_key)
