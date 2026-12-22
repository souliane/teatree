"""Which admin-channel thread a card joins: one thread per topic, the card's ticket, else what the card is about.

The first card of a topic posted in the admin channel opens the thread; every later card of the topic is a reply
in it. A card that goes to someone's private chat keeps its own routing.
"""

from hashlib import sha256

from django.utils import timezone

from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.reask_cadence import first_posted_at
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_dm_thread import TicketDmPost
from teatree.core.notify_targets import question_addressee
from teatree.core.owner_dm.question_ticket import single_question_ticket_id
from teatree.core.retention.owner_registry import configured_slack_owner_ids


def topic_key(row: DeferredQuestion) -> str:
    """``ticket:<pk>`` when the card names one ticket, else a hash of what it is about; empty when neither."""
    card = QuestionCard.from_row(row.evidence, row.options_json) if isinstance(row.evidence, dict) else None
    if (ticket_id := _ticket_of(row, card)) is not None:
        return f"ticket:{ticket_id}"
    subject = card.subject_key().strip().casefold() if card is not None else ""
    return f"subject:{sha256(subject.encode()).hexdigest()}" if subject else ""


def thread_root(row: DeferredQuestion, *, owner_id: str) -> str:
    """The thread an unposted card goes to: its topic's thread in its channel; empty when it opens the thread."""
    if row.thread_ts:
        return row.thread_ts
    channel = question_addressee(row, owner_id=owner_id).channel
    key = row.topic_key or topic_key(row)
    if not channel or not key:
        return ""
    root = (
        DeferredQuestion.objects.filter(slack_channel=channel, topic_key=key)
        .exclude(pk=row.pk)
        .exclude(thread_ts="")
        .order_by("pk")
        .values_list("thread_ts", flat=True)
        .first()
    ) or _request_thread(row, channel)
    DeferredQuestion.objects.filter(pk=row.pk).update(topic_key=key, thread_ts=root)
    row.topic_key, row.thread_ts = key, root
    return root


def _request_thread(row: DeferredQuestion, channel: str) -> str:
    """The thread of the message a card was raised for, when that message is in the card's channel.

    A conversation's task (the coordinator's) answers many messages, so its first message is no card's request.
    """
    task = row.parked_task
    if task is None or task.ticket.is_conversation():
        return ""
    origin = task.slack_answer_context()
    return str(origin.get("slack_ts") or "") if origin.get("channel") == channel else ""


def answered_in_thread(rows: list[DeferredQuestion]) -> set[int]:
    """The pks of the cards an admin or the card's own addressee wrote under, in its thread, after it was posted."""
    roots = {row.pk: {card_thread(row)} for row in rows}
    hosting = TicketDmPost.objects.filter(question__in=rows, thread__root_ts__gt="")
    for question_id, root_ts in hosting.values_list("question_id", "thread__root_ts"):
        roots[question_id].add(root_ts)
    replies = PendingChatInjection.objects.filter(
        channel__in={row.slack_channel for row in rows}, thread_ts__in=set().union(*roots.values())
    ).exclude(user_id="")
    by_admins = set(
        replies.sent_by_owners(configured_slack_owner_ids()).values_list("channel", "thread_ts", "slack_ts")
    )
    addressees = {row.pk: question_addressee(row, owner_id="").user_id for row in rows}
    written = list(replies.values_list("channel", "thread_ts", "slack_ts", "user_id"))
    return {
        row.pk
        for row in rows
        if any(
            c == row.slack_channel
            and t in roots[row.pk]
            and ts > row.slack_ts
            and ((c, t, ts) in by_admins or user == addressees[row.pk])
            and reply_is_for(row, thread_ts=t, reply_ts=ts)
            for c, t, ts, user in written
        )
    }


def card_thread(row: DeferredQuestion) -> str:
    """The Slack thread a posted card sits in: its topic thread, else its own message."""
    return row.thread_ts or row.slack_ts


def reply_is_for(row: DeferredQuestion, *, thread_ts: str, reply_ts: str) -> bool:
    """Whether a reply in *thread_ts* answers *row*: in a topic thread, the one card waiting then, else the newest."""
    if not row.thread_ts or thread_ts != row.thread_ts:
        return True
    before = list(
        DeferredQuestion.objects.filter(
            slack_channel=row.slack_channel, thread_ts=row.thread_ts, slack_ts__gt="", slack_ts__lt=reply_ts
        ).order_by("-slack_ts", "-pk")
    )
    # The binder answers a pending card now; this reads a past reply, so later answers must not reattribute it.
    written = first_posted_at(reply_ts, timezone.now())
    waiting = [
        card for card in before if all(at is None or at > written for at in (card.answered_at, card.dismissed_at))
    ]
    if len(waiting) > 1:
        return False
    one = waiting[0] if waiting else next(iter(before), None)
    return one is not None and one.pk == row.pk


def record_opened_thread(row: DeferredQuestion) -> None:
    """A just-posted topic card with no thread yet opened its topic's thread with its own message."""
    if not row.topic_key or not row.slack_ts or row.thread_ts:
        return
    DeferredQuestion.objects.filter(pk=row.pk, thread_ts="").update(thread_ts=row.slack_ts)
    row.thread_ts = row.slack_ts


def _ticket_of(row: DeferredQuestion, card: QuestionCard | None) -> int | None:
    """The work item the card is about; a conversation row (the coordinator's) is the topic of no card."""
    asked = single_question_ticket_id(row)
    if asked is not None and not Ticket.objects.get(pk=asked).is_conversation():
        return asked
    url = card.about.url.rstrip("/") if card is not None and card.about is not None else ""
    return Ticket.objects.filter(issue_url__in={url, f"{url}/"}).values_list("pk", flat=True).first() if url else None
