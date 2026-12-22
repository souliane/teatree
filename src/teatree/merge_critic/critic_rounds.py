"""A bound on merge-critic rounds: the round bound of failed heads on one item stops the fix rounds and asks once.

It also says when a refusal is still being handled, which the forgotten-merge detector reads.
"""

import logging
from collections.abc import Iterable
from datetime import datetime

from django.db import OperationalError, transaction
from django.db.models import Max, QuerySet
from django.utils import timezone

from teatree.core.gates.merge_quality_gate import covering_verdict, unmet_items
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.fix_round_decision import keep_fixing_option, round_bound
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.modelkit.question_card import CardOption, QuestionCard, counted
from teatree.core.models import CriticVerdict, DeferredQuestion, MergeClear, Task, Ticket
from teatree.core.models.owner_card_subject import merge_request_subject, ticket_title
from teatree.loop.scanners.base import ScanSignal
from teatree.merge_critic.critic_refusals import apply_run_again_answers
from teatree.merge_gates.followup_signal import followup_signal
from teatree.merge_gates.merge_gates import MERGE_TRANSITION
from teatree.ops.models import CriticItemWaiver, CriticWaiverError

logger = logging.getLogger(__name__)

CARD_PREFIX = "critic-rounds:"
_WAIVE = "Waive it"


def _asks(ticket: Ticket, slug: str = "") -> QuerySet[DeferredQuestion]:
    scope = f"{slug}:" if slug else ""
    return DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{CARD_PREFIX}{ticket.pk}:{scope}")


def failed_heads(ticket: Ticket, slug: str) -> set[str]:
    """The heads whose merge verdict failed *slug*, counted since the owner last answered a question about it."""
    since = _asks(ticket, slug).aggregate(since=Max("answered_at"))["since"]
    verdicts = CriticVerdict.objects.filter(ticket=ticket, transition=MERGE_TRANSITION)
    if since is not None:
        verdicts = verdicts.filter(recorded_at__gt=since)
    return {
        verdict.head_sha
        for verdict in verdicts
        if any(item.slug == slug and item.is_fail() for item in verdict.item_verdicts())
    }


def bound_rounds() -> str:
    return counted(round_bound(), "round")


def exhausted(ticket: Ticket, slugs: Iterable[str]) -> list[str]:
    return [slug for slug in slugs if len(failed_heads(ticket, slug)) >= round_bound()]


def ask_once(ticket: Ticket, slug: str, url: str) -> DeferredQuestion | None:
    """The owner's question for this window of rounds, or ``None`` while one is still open."""
    asked = _asks(ticket, slug)
    if asked.filter(answered_at__isnull=True).exists():
        return None
    check, bound = slug.replace("_", " "), round_bound()
    question = (
        f"Waive the {check} check on every merge request of this ticket, "
        f"after <{url}|this one> failed it in {counted(bound, 'review round')}?"
    )
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=(
            f"The critic failed the {check} check at {bound} different versions of the branch.",
            "The complete list is on the status note of the merge request.",
        ),
        blocker="Only the owner can decide to merge past a failed quality check.",
        why=f"{counted(bound, 'round')} of fixes did not pass this check, so another round may not either.",
        if_unanswered="No merge request of this ticket merges past the check, and I bump this card until you answer.",
        options=(
            keep_fixing_option("start another round of fixes with the full list"),
            CardOption(
                _WAIVE, "let every merge request of this ticket merge without that check, at any version of its branch"
            ),
        ),
        about=merge_request_subject(url, ticket_title(ticket)),
    )
    return DeferredQuestion.record(
        question, dedupe_marker=f"{CARD_PREFIX}{ticket.pk}:{slug}:{asked.count() + 1}", card=card
    )


def _grant_once(question: DeferredQuestion, owner: str) -> int:
    claimed = DeferredQuestion.objects.filter(pk=question.pk, applied_at__isnull=True).update(applied_at=timezone.now())
    _, ticket_pk, slug, _ = question.dedupe_marker.split(":")
    # Only an admin's tap on the waiver itself: a typed reply, a policy's and an agent's answer never waive.
    waived = question.answered_by_an_admin and option_label(question.answer_text).casefold() == _WAIVE.casefold()
    if not (claimed and waived):
        return 0
    why = f"the owner answered {question.answer_text.strip()!r} to question {question.pk}"
    try:
        CriticItemWaiver.grant(
            ticket=Ticket.objects.get(pk=int(ticket_pk)), slug=slug, approved_by=owner, why=why, question=question
        )
    except (CriticWaiverError, Ticket.DoesNotExist):
        logger.exception("critic waiver for question %s was refused", question.pk)
        return 0
    return 1


def ask_all(ticket: Ticket, slugs: list[str], url: str) -> str:
    """Ask the owner once about each bound check; returns their names as a report words them."""
    for slug in slugs:
        ask_once(ticket, slug, url)
    return ", ".join(slug.replace("_", " ") for slug in slugs)


def ask_owner(url: str, ticket: Ticket, bound: list[str]) -> ScanSignal:
    checks, rounds = ask_all(ticket, bound, url), bound_rounds()
    return followup_signal(
        "critic_bound",
        url,
        f"{checks} failed {rounds}; the owner is asked and no more fix rounds start",
        status=f"the {checks} check failed {rounds}; waiting for the owner, no more fix rounds",
    )


def apply_answers(owner: str) -> int:
    """Grant the waiver for every answered "Waive it"; each answer is acted on once. Returns the waivers granted."""
    apply_run_again_answers()
    answered = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=CARD_PREFIX, answered_at__isnull=False, applied_at__isnull=True
    )
    if answered.exists() and (refusal := CriticItemWaiver.approver_refusal(owner)):
        logger.warning("critic waiver answers wait for an owner who can waive: %s", refusal)
        return 0
    granted = 0
    for question in answered:
        try:
            with transaction.atomic():
                granted += _grant_once(question, owner)
        except OperationalError:
            logger.exception("critic waiver answer %s hit the database; the next scan retries it", question.pk)
    return granted


def held_by_the_merge_critic(clear: MergeClear, *, cutoff: datetime) -> bool:
    """Whether the critic refused this CLEAR's exact head and someone is still on the refusal."""
    ticket = resolve_gated_ticket(slug=clear.slug, pr_id=clear.pr_id)
    if ticket is None:
        return False
    verdict = covering_verdict(ticket, clear.reviewed_sha)
    if verdict is None or not unmet_items(verdict):
        return False
    fix_round = ticket.tasks.filter(phase__in=phase_spellings("coding"), created_at__gt=verdict.recorded_at)
    return (
        verdict.recorded_at > cutoff
        or fix_round.exclude(status=Task.Status.FAILED).exists()
        or _asks(ticket).filter(answered_at__isnull=True, dismissed_at__isnull=True).exists()
    )
