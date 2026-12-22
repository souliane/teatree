"""The issue links a Slack thread gives a later reply in it: the thread's subject and the admin's own earlier words.

The subject is the issue the factory holds for the thread (the ticket its card, question, binding or ticket thread
belongs to) and the links of the factory's own root post. Any other message counts only as the replying admin's own
words. Quoted or relayed lines never count, in any message. A changed or system message never counts. A thread that
cannot be read raises, so it never reads as a thread that linked nothing.
"""

from typing import Protocol, runtime_checkable

from django.db.models import Q

from teatree.core.answering.coordinator_actions import unquoted_words
from teatree.core.models import DeferredQuestion, ThreadBinding, TicketDmPost, TicketDmThread
from teatree.types import RawAPIDict, ts_seconds
from teatree.url_classify import find_forge_refs


@runtime_checkable
class ThreadReader(Protocol):
    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]: ...  # pragma: no branch

    def is_own_message(self, message: RawAPIDict) -> bool: ...  # pragma: no branch


class ThreadUnreadError(RuntimeError):
    """The thread the admin replied in could not be read."""


def links_given_before(reader: object, *, channel: str, thread_ts: str, before_ts: str, sender: str) -> list[str]:
    """The thread's subject links, then the links *sender* or the factory's root post gave before *before_ts*."""
    if not thread_ts or thread_ts == before_ts:
        return []
    if not isinstance(reader, ThreadReader):
        msg = "no messaging backend can read the thread the message replies in"
        raise ThreadUnreadError(msg)
    try:
        messages = reader.fetch_thread_replies(channel=channel, thread_ts=thread_ts)
    except Exception as error:
        msg = f"the thread the message replies in could not be read ({error})"
        raise ThreadUnreadError(msg) from error
    given = [
        ref
        for message in messages
        if _before(message, before_ts) and not (message.get("subtype") or message.get("edited"))
        for ref in find_forge_refs(_counted_words(reader, message, sender, thread_ts))
    ]
    return list(dict.fromkeys([*subject_links(channel, thread_ts), *given]))


def subject_links(channel: str, thread_ts: str) -> list[str]:
    """The issue links of the tickets the factory holds as the subject of the thread *thread_ts* in *channel*."""
    cards = DeferredQuestion.objects.filter(slack_channel=channel).filter(
        Q(slack_ts=thread_ts) | Q(thread_ts=thread_ts)
    )
    tickets = [
        *(
            subject.ticket
            for card in cards.select_related("parked_task__ticket", "task_session__ticket")
            if (subject := card.parked_task or card.task_session) is not None
        ),
        *(binding.ticket for binding in ThreadBinding.objects.filter(channel=channel, thread_ts=thread_ts)),
        *(thread.ticket for thread in TicketDmThread.objects.filter(channel=channel, root_ts=thread_ts)),
        *(post.thread.ticket for post in TicketDmPost.objects.filter(channel=channel, slack_ts=thread_ts)),
    ]
    return list(dict.fromkeys(ticket.issue_url for ticket in tickets if ticket.issue_url))


def _counted_words(reader: ThreadReader, message: RawAPIDict, sender: str, thread_ts: str) -> str:
    words = unquoted_words(str(message.get("text") or ""))
    if reader.is_own_message(message):
        return words if message.get("ts") == thread_ts else ""
    if message.get("user") == sender and not message.get("bot_id"):
        return words
    return ""


def _before(message: RawAPIDict, before_ts: str) -> bool:
    return 0 < ts_seconds(message.get("ts")) < ts_seconds(before_ts)
