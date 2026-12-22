"""Fix rounds on an own merge request: started through one gate, counted, bounded, one owner card at the bound."""

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256

from django.db import transaction
from django.utils import timezone

from teatree.config.phase_names import phase_spellings
from teatree.core.merge.head_overlap import overlap_refusal
from teatree.core.modelkit.fix_round_decision import (
    asks_for_smaller_steps,
    generation_suffix,
    keep_fixing_option,
    keeps_fixing,
    round_bound,
    smaller_steps_option,
)
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import identifiers_as_words, one_sentence, plain_words
from teatree.core.modelkit.question_card import QuestionCard, counted
from teatree.core.models import DeferredQuestion, DeferredQuestionError, OwnMrStatus, RedMrFixAttempt, Task, Ticket
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.plan_decision import OWN_MR_FIX_ROUND_MARKER
from teatree.loop.dispatch_gates import claim_red_mr_fix, claimed_red_mr_fix, fix_kind_of
from teatree.loop.dispatch_tables import ActionPayload
from teatree.loop.fix_dispatch import FIX_REASON_BY_KIND, fix_reason
from teatree.loop.fix_round_failures import failing_jobs, still_failing
from teatree.loop.scanners.own_mr_ci_facts import RedPipelineFacts
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

CARD_PREFIX = "own-mr-fix-bound:"
_OVERLAP_KEY = "overlap_refusal"


@dataclass(frozen=True, slots=True)
class FixRound:
    task: Task | None = None
    refusal: str = ""
    unresolved: bool = False


def start_fix_round(
    ticket: Ticket,
    payload: ActionPayload,
    *,
    brief: Callable[[], str],
    ready: Callable[[Ticket], bool] = lambda _ticket: True,
) -> FixRound:
    """Start the debugging round on an own merge request unless an older open PR may overlap it, the bound or the claim.

    The overlap is read outside a transaction, which would hold its locks through the forge and git reads. A refused
    mint rolls the head's claim back with it and comes back as this merge request's refusal, never as an exception.
    """
    pr_url = str(payload.get("pr_url") or payload.get("url") or "")
    if not fix_claim_held(payload) and (held := _overlap_hold(ticket, pr_url)):
        return FixRound(refusal=f"waits: {held}")
    reason = f"{OWN_MR_FIX_ROUND_MARKER} {brief()}"
    try:
        with transaction.atomic():
            ticket.refresh_from_db()
            if (stopped := _stopped(ticket, payload, pr_url, ready=ready)) is not None:
                return stopped
            if not claim_fix_round(payload):
                return FixRound(refusal="already attempted on this head")
            if _OVERLAP_KEY in (ticket.extra or {}):
                ticket.merge_extra(pop_keys=[_OVERLAP_KEY])
            return FixRound(task=ticket.schedule_implementing("debugging", reason=reason))
    except TaskMintRefusedError as refused:
        logger.info("No fix round on %s: %s", pr_url, refused)
        return FixRound(refusal=str(refused), unresolved=True)


def _stopped(
    ticket: Ticket, payload: ActionPayload, pr_url: str, *, ready: Callable[[Ticket], bool]
) -> FixRound | None:
    if not ready(ticket):
        return FixRound(refusal="the ticket takes no fix round now")
    if at_bound := _refuse_at_bound(payload, pr_url):
        return FixRound(refusal=at_bound)
    if _findings_rounds_stop(ticket, payload, pr_url):
        from teatree.core.review.held_head_round import findings_rounds_stop_reason

        return FixRound(refusal=findings_rounds_stop_reason(), unresolved=True)
    return None


def _findings_rounds_stop(ticket: Ticket, payload: ActionPayload, pr_url: str) -> bool:
    """Whether review-findings rounds stop here: the bound's rounds ran since the head last moved past a stop.

    Counted across heads, because each round's own push moves the head a reviewing bot answers.
    """
    from teatree.core.review.held_head_round import FINDINGS_STOP_KEY, findings_rounds_spent

    head_sha = str(payload.get("head_sha") or "")
    if fix_kind_of(payload) != RedMrFixAttempt.Kind.REVIEW_FINDINGS or not findings_rounds_spent(
        ticket, pr_url, head_sha
    ):
        return False
    stops = dict((ticket.extra or {}).get(FINDINGS_STOP_KEY) or {})
    if (stops.get(pr_url) or {}).get("head") != head_sha:
        logger.info("Review findings rounds on %s stop at head %s", pr_url, head_sha)
        stops[pr_url] = {"head": head_sha, "at": timezone.now().isoformat()}
        ticket.merge_extra(set_keys={FINDINGS_STOP_KEY: stops})
    return True


def _overlap_hold(ticket: Ticket, pr_url: str) -> str | None:
    if (ref := pr_ref_from_url(pr_url)) is None or (held := overlap_refusal(ref=ref, ticket=ticket)) is None:
        return None
    if (ticket.extra or {}).get(_OVERLAP_KEY) != held:
        logger.info("The fix of %s waits: %s", pr_url, held)
        ticket.merge_extra(set_keys={_OVERLAP_KEY: held})
    return held


def bound_marker(pr_url: str, head_sha: str = "") -> str:
    """The card's key: the merge request at its round bound, or one head its finished round left red."""
    key = f"{pr_url}@{head_sha}" if head_sha else pr_url
    return f"{CARD_PREFIX}{sha256(key.encode()).hexdigest()[:24]}"


def _rounds(pr_url: str) -> list[Task]:
    """The debugging tasks minted for *pr_url* with the red-MR fix brief — a claim that minted nothing is no round."""
    brief = FIX_REASON_BY_KIND[RedMrFixAttempt.Kind.CI_RED].format(pr_url=pr_url)
    not_a_longer_number = re.compile(f"{re.escape(brief)}(?!\\d)")
    candidates = Task.objects.filter(phase__in=phase_spellings("debugging"), execution_reason__contains=brief)
    return [task for task in candidates if not_a_longer_number.search(task.execution_reason)]


def kept_fixing(card_prefix: str, pr_url: str) -> DeferredQuestion | None:
    """The newest applied admin answer on a *card_prefix* card about *pr_url* that kept its fixing going."""
    answers = (
        DeferredQuestion.objects.about_merge_request(pr_url)
        .filter(dedupe_marker__startswith=card_prefix, applied_at__isnull=False)
        .order_by("-answered_at", "-pk")
    )
    return next((row for row in answers if keeps_fixing(row.answer_text)), None)


def _window(pr_url: str) -> tuple[list[Task], DeferredQuestion | None]:
    """The rounds spent since the last Keep fixing answer, and that answer."""
    rounds, kept = _rounds(pr_url), kept_fixing(CARD_PREFIX, pr_url)
    if kept is None or kept.answered_at is None:
        return rounds, None
    return [task for task in rounds if task.created_at is not None and task.created_at > kept.answered_at], kept


def rounds_spent(pr_url: str) -> int:
    return len(_window(pr_url)[0])


def _minted_a_round(claim: RedMrFixAttempt) -> bool:
    return claim.kind != RedMrFixAttempt.Kind.CI_RED or any(
        task.created_at is not None and task.created_at >= claim.dispatched_at for task in _rounds(claim.pr_url)
    )


def fix_claim_held(payload: ActionPayload) -> bool:
    """Whether this head's fix slot is taken; a red-job claim that minted no round holds nothing."""
    claim = claimed_red_mr_fix(payload)
    return claim is not None and _minted_a_round(claim)


def claim_fix_round(payload: ActionPayload) -> bool:
    """Claim this head's fix slot, freeing a red-job claim that minted no round; on an approved head, a blocking one."""
    from teatree.core.review.held_head_round import head_fix_refusal

    pr_url, head_sha = str(payload.get("pr_url") or ""), str(payload.get("head_sha") or "")
    if refusal := head_fix_refusal(pr_url, head_sha, blocking=_blocks_the_merge(payload)):
        logger.info("No fix round on %s: %s", payload.get("pr_url"), refusal)
        return False
    claim = claimed_red_mr_fix(payload)
    if claim is not None and not _minted_a_round(claim):
        claim.delete()
    return claim_red_mr_fix(payload)


def _blocks_the_merge(payload: ActionPayload) -> bool:
    """A red pipeline, a conflict or a colleague's own change request: nothing merges without its fix."""
    kind = fix_kind_of(payload)
    if kind == RedMrFixAttempt.Kind.REVIEW_FINDINGS:
        return payload.get("head_finding") is not True
    return kind in {RedMrFixAttempt.Kind.CI_RED, RedMrFixAttempt.Kind.MERGE_CONFLICT}


def round_in_flight(pr_url: str) -> bool:
    return any(task.status in Task.Status.active() for task in _rounds(pr_url))


def _asked(marker: str) -> bool:
    return DeferredQuestion.objects.filter(dedupe_marker=marker).exists()


def _idled_after_its_round(payload: Mapping[str, object], pr_url: str, head_sha: str) -> bool:
    """A finished round left this head red with nothing acting on it: the same round again would repeat it."""
    stuck = OwnMrStatus.objects.stuck(counting_this_tick=True)
    return stuck.filter(pr_url=pr_url, head_sha=head_sha).exists() and fix_claim_held({**payload, "url": pr_url})


def _card_marker(payload: Mapping[str, object], pr_url: str) -> str:
    """The marker of the card that stops rounds on this merge request at this head, or '' while rounds go on."""
    rounds, kept = _window(pr_url)
    generation = generation_suffix(kept.pk if kept is not None else None)
    if len(rounds) >= round_bound():
        return bound_marker(pr_url) + generation
    head_sha = str(payload.get("head_sha") or "")
    head_marker = bound_marker(pr_url, head_sha) + generation
    if head_sha and (_asked(head_marker) or _idled_after_its_round(payload, pr_url, head_sha)):
        return head_marker
    return ""


def owner_asked_at_bound(pr_url: str, head_sha: str) -> bool:
    """This head's round-bound card was posted, or an owner card about this merge request not of that kind is open."""
    marker = _card_marker({"head_sha": head_sha}, pr_url)
    if marker and _asked(marker):
        return True
    about_it = DeferredQuestion.objects.about_merge_request(pr_url) & DeferredQuestion.owner_pending()
    return about_it.exclude(dedupe_marker__startswith=CARD_PREFIX).exists()


def _refuse_at_bound(payload: Mapping[str, object], pr_url: str) -> str:
    """Why *pr_url* spends no more fix rounds on this red head, else ''; the first refusal posts its one owner card."""
    if fix_kind_of(dict(payload)) != RedMrFixAttempt.Kind.CI_RED or not (marker := _card_marker(payload, pr_url)):
        return ""
    facts = RedPipelineFacts.for_signal(payload, url=pr_url) or RedPipelineFacts()
    head_sha = str(payload.get("head_sha") or "")
    try:
        _post_bound_card(pr_url, str(payload.get("title") or ""), head_sha, facts, marker=marker)
    except DeferredQuestionError as refused:
        logger.warning("No owner card at the fix round bound of %s: %s", pr_url, refused)
        return "bound reached, the card was refused"
    return "bound reached, card posted"


def apply_answer(row: DeferredQuestion) -> bool:
    """An admin's Keep fixing frees the merge request's fix slots, so the next tick starts the next round."""
    if not row.answered_by_an_admin:
        return False
    about = row.evidence.get("about")
    pr_url = str(about.get("url") or "") if isinstance(about, Mapping) else ""
    if pr_url and keeps_fixing(row.answer_text):
        RedMrFixAttempt.objects.filter(pr_url=pr_url, kind=RedMrFixAttempt.Kind.CI_RED).delete()
    return True


def fix_brief(payload: ActionPayload, pr_url: str) -> str:
    """After a Keep fixing answer the brief names the rounds that failed and asks for the root cause first."""
    reason = fix_reason(payload, pr_url)
    kept = kept_fixing(CARD_PREFIX, pr_url) if fix_kind_of(payload) == RedMrFixAttempt.Kind.CI_RED else None
    if kept is None or kept.answered_at is None:
        return reason
    failed = [task for task in _rounds(pr_url) if task.created_at is not None and task.created_at <= kept.answered_at]
    facts = RedPipelineFacts.for_signal(payload, url=pr_url) or RedPipelineFacts()
    smaller = (
        " Fix only the first failing job in this round and commit it on its own before touching the rest."
        if asks_for_smaller_steps(kept.answer_text)
        else ""
    )
    return (
        f"{reason}\nAn admin chose Keep fixing after {counted(len(failed), 'fix round')} that left it red "
        f"({', '.join(f'TODO-{task.pk}' for task in failed) or 'none recorded'}); "
        f"the failing job is {failing_jobs(facts)}. "
        f"Find the root cause of that failure first, then take a different approach than those rounds.{smaller}"
    )


def _post_bound_card(pr_url: str, title: str, head_sha: str, facts: RedPipelineFacts, *, marker: str) -> None:
    from teatree.core.models.owner_card_subject import merge_request_subject

    rounds = _window(pr_url)[0]
    spent = counted(len(rounds), "fix round")
    DeferredQuestion.record(
        f"Should I keep fixing the merge request that still fails after {spent}?",
        dedupe_marker=marker,
        card=QuestionCard(
            decision=AdminDecision.ARCHITECTURE,
            checked=(
                still_failing(pr_url, facts, spent),
                plain_words(f"The last error line is: {facts.error_line or 'not read'}"),
                _what_the_rounds_changed(pr_url, rounds, head_sha),
                one_sentence(f"The target branch's latest pipeline is {facts.target_pipeline or 'not read'}"),
            ),
            blocker="Another round like the last ones would repeat work that did not turn it green.",
            why="I start no more fix rounds on it until you decide, and I bump this card until you do.",
            options=(
                keep_fixing_option(
                    "I start another round that finds the root cause of the failing job first "
                    "and takes a different approach."
                ),
                smaller_steps_option(
                    "I start another round that fixes only the first failing job and commits it on its own."
                ),
            ),
            about=merge_request_subject(pr_url, identifiers_as_words(title)),
        ),
    )


def _what_the_rounds_changed(pr_url: str, rounds: list[Task], head_sha: str) -> str:
    if not rounds:
        return "No fix round is recorded for it."
    if not head_sha:
        return "The latest commit of the merge request was not read."
    claims = RedMrFixAttempt.objects.filter(pr_url=pr_url, kind=RedMrFixAttempt.Kind.CI_RED).order_by("dispatched_at")
    last = max((task.created_at for task in rounds if task.created_at), default=None)
    started_at = [claim.head_sha for claim in claims if last and claim.dispatched_at <= last]
    if not started_at:
        return "The commit the last fix round started from is not recorded."
    moved = "the one" if started_at[-1] == head_sha else "newer than the one"
    return f"The latest commit of the merge request is {moved} the last fix round started from."
