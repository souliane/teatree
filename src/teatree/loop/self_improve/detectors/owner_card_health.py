"""Owner cards stuck on the way to Slack or on the way back, for the lifecycle check to report as internal work."""

import importlib
from dataclasses import dataclass
from datetime import datetime, timedelta

from teatree.core.modelkit.card_composition import ERROR_KEY
from teatree.core.models import DeferredQuestion, PendingChatInjection
from teatree.core.owner_dm.card_topics import card_thread
from teatree.core.retention.owner_registry import configured_slack_owner_ids

REPLY_WAIT = timedelta(minutes=30)
_NOT_APPLIED = ("", PendingChatInjection.AnswerKind.QUESTION_REPLY)
_NAMED_ERRORS = 3


@dataclass(frozen=True, slots=True)
class CardFault:
    kind: str
    cause: str
    ids: list[int]
    action: str


def unworded_cards() -> dict[int, str]:
    """Never-sent owner cards the composer gave up wording, each with the error its last try stored."""
    # Reached by name: the composer sits behind a module boundary this package does not declare.
    composer = importlib.import_module("teatree.loop.owner_card_composer")
    return {
        row.pk: str(row.evidence.get(ERROR_KEY, "unknown"))
        for row in composer.uncomposable_pending()
        if not row.slack_ts
    }


def cards_held_for_check() -> list[int]:
    """Pending owner cards the composer holds for the factory to check first."""
    holds = importlib.import_module("teatree.loop.owner_card_hold")
    return [row.pk for row in holds.held_for_check()]


def _unapplied_replies(now: datetime) -> list[int]:
    """Cards still waiting in Slack although the owner typed in their thread and nothing applied or handed it on."""
    replies = (
        PendingChatInjection.objects.filter(received_at__lt=now - REPLY_WAIT, answer_kind__in=_NOT_APPLIED)
        .exclude(thread_ts="")
        .sent_by_owners(configured_slack_owner_ids())
    )
    threads = set(replies.values_list("channel", "thread_ts"))
    waiting = DeferredQuestion.owner_pending().exclude(slack_ts="")
    return [
        card.pk
        for card in waiting.only("slack_channel", "slack_ts", "thread_ts")
        if (card.slack_channel, card_thread(card)) in threads
    ][:100]


def card_faults(now: datetime, unworded: dict[int, str]) -> list[CardFault]:
    faults = []
    if unworded:
        errors = "; ".join(sorted(set(unworded.values()))[:_NAMED_ERRORS])
        faults.append(
            CardFault(
                kind="outbound_unworded",
                cause="card_wording_failed",
                ids=sorted(unworded)[:100],
                action=(
                    f"Find why the model turn that words an owner card keeps failing (last error: {errors}) and "
                    "repair that lane; the card stays pending and unsent until a turn words it, so never dismiss it "
                    "and never send the unworded template."
                ),
            )
        )
    if held := cards_held_for_check():
        faults.append(
            CardFault(
                kind="outbound_held",
                cause="card_held_for_check",
                ids=held[:100],
                action=(
                    "The card composer held these owner cards for the factory to check first; the doctor names what "
                    "each needs and what becomes of it. Check the fact or take the step yourself and give the task "
                    "waiting on the card what it needs; never send a card as it stands."
                ),
            )
        )
    if unapplied := _unapplied_replies(now):
        faults.append(
            CardFault(
                kind="outbound_reply_unbound",
                cause="owner_reply_not_applied",
                ids=unapplied,
                action=(
                    "The owner replied in the Slack thread of a card that is still pending. Find why the answer "
                    "cycle did not apply the reply or hand it to the coordinator, repair that path and let it "
                    "process the stored reply; never ask the owner again and never answer the card for them."
                ),
            )
        )
    return faults
