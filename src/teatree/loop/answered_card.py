"""The card a reply the loop took as an answer was applied to, read from the database alone."""

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.core.models.question_text import addressed_question
from teatree.core.models.ticket_dm_thread import TicketDmPost, TicketDmThread


def answered_card(reply: PendingChatInjection) -> DeferredQuestion | None:
    """The one card answered since *reply* arrived under the key the loop binds it by, else ``None``.

    The keys are the loop's own: the card a ``#<id>`` reply names, a ticket thread's posts, the cards posted from a
    thread's root, and any card of the channel for a top-level reply. Two fitting cards bind nothing, so a worker reads
    the message rather than the wrong card taking it.
    """
    answered = DeferredQuestion.objects.filter(
        slack_channel=reply.channel, answered_at__gte=reply.received_at, slack_ts__gt="", slack_ts__lt=reply.slack_ts
    )
    if (addressed := addressed_question(reply.text)) is not None:
        fitting = answered.filter(pk=addressed[0])
    elif not reply.thread_ts:
        fitting = answered
    elif (thread := TicketDmThread.objects.filter(channel=reply.channel, root_ts=reply.thread_ts).first()) is not None:
        posts = TicketDmPost.objects.filter(thread=thread, question_id__isnull=False)
        fitting = answered.filter(pk__in=posts.values("question_id"))
    else:
        fitting = answered.filter(slack_ts__gte=reply.thread_ts)
    cards = list(fitting.order_by("pk")[:2])
    return cards[0] if len(cards) == 1 else None
