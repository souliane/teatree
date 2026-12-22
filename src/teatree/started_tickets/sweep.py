"""The recovery sweep: owner answers, due defaults, then started tickets: a phase held for a push first, oldest next."""

import datetime as dt
import logging
from contextlib import nullcontext
from dataclasses import dataclass
from itertools import starmap

from django.utils import timezone

from teatree.core.models import Ticket
from teatree.core.models.blocked_work import retire_may_proceed
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.ticket_external_review import live_tickets, reviewer_candidates
from teatree.loop.tick_budget import bounded_pass, pass_spent
from teatree.started_tickets import (
    asks,
    cards,
    ci_definition,
    coordinator_reply,
    delivery,
    drain,
    ended_wait,
    halts,
    ladder,
    owed_merge_request,
    owed_read,
    phases,
    recovery,
    replies,
    stranded,
    venue_halt,
    waits,
)
from teatree.started_tickets import rotation as walk_rotation
from teatree.started_tickets.admin_answer import APPLIED_TO, affirmative, applied_to, followed_by_a_task
from teatree.started_tickets.dispatch import run as dispatch_outside_transaction
from teatree.started_tickets.review_preflight import read_before_scheduling, review_states
from teatree.started_tickets.settle import Settled, Settler
from teatree.started_tickets.verdict import (
    AUTHOR_STARTED,
    IDLE_GRACE,
    Context,
    Kind,
    Unclassifiable,
    Verdict,
    classify_or_skip,
    started_tickets,
    waiting_verdict,
)
from teatree.started_tickets.window import error_action, run_in_window
from teatree.ticket_intake import intake_start_gate

_EPOCH = dt.datetime.min.replace(tzinfo=dt.UTC)
#: Reading tickets stops after this share of a bounded pass, so acting on what was read always gets the rest.
READING_SECONDS = 20.0
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Outcome:
    ticket: int
    url: str
    state: str
    kind: str
    reason: str
    action: str


def sweep(*, dry_run: bool = False) -> list[Outcome]:
    """Act on every started ticket; with *dry_run*, say what would be done and write nothing."""
    if not dry_run:
        _apply_start_answers()
        _close_cards_of_finished_tickets()
    outcomes, acted = _apply_answers(dry_run=dry_run)
    settler = Settler(now=timezone.now(), dry_run=dry_run)
    settled_first = not dry_run and settler.overdue()
    if settled_first:
        outcomes.extend(_settled(settler.run(skip=acted, budgeted=False)))
    rotation = walk_rotation.Rotation(0) if dry_run else walk_rotation.Rotation.load()
    started = started_tickets()
    # A phase held back for a push goes first: the older tickets ahead of it spend the tick on every pass.
    held = {ticket.pk for ticket in started if stranded.holds_unpublished_commit(ticket)}
    with nullcontext() if dry_run else bounded_pass(READING_SECONDS):
        ctx = Context.build()
        walked, verdicts, unclassifiable = _classify_untouched(
            ctx, sorted(rotation.order(started), key=lambda t: t.pk not in held), acted, dry_run=dry_run
        )
    outcomes.extend(unclassifiable)
    unfinished: set[int] = set()
    for verdict in sorted(verdicts, key=lambda v: (v.ticket.pk not in held, v.idle_since or _EPOCH, v.ticket.pk)):
        if pass_spent():
            unfinished.add(verdict.ticket.pk)
            continue
        outcomes.append(_outcome(verdict, _action(verdict, dry_run=dry_run)))
    if not dry_run:
        rotated = [pk for pk in walked if pk not in held]
        walk_rotation.save(rotated, unfinished=unfinished, complete=len(walked) == len(started))
    # Last: its one workspace scan can outlast the whole pass, and a dispatched run adopts its own checkouts.
    if not settled_first:
        outcomes.extend(_settled(settler.run(skip=acted)))
    return outcomes


def _settled(settled: list[Settled]) -> list[Outcome]:
    return [_outcome_of(one.ticket, one.kind, one.reason, one.action) for one in settled]


def _apply_start_answers() -> None:
    """The owner's answers on intake start questions; a failure never keeps the started tickets from recovery."""
    try:
        applied = intake_start_gate.apply_answers()
    except Exception:
        logger.exception("applying the answers to the intake start questions failed")
        return
    if applied:
        logger.info("applied %d answer(s) to intake start questions", applied)


def _close_cards_of_finished_tickets() -> None:
    """Close the cards of tickets that left the started states; redo a card raised before its evidence was read."""
    for ask in asks.pending_asks().values():
        if pass_spent():
            return
        try:
            _close_or_refresh(ask)
        except Exception:
            logger.exception("Closing or refreshing question %s failed", ask.question.pk)
    owed_merge_request.close_overtaken(_still_started)


def _close_or_refresh(ask: asks.Ask) -> None:
    ticket = Ticket.objects.filter(pk=ask.ticket_pk).first()
    if ticket is None:
        return
    if not _still_started(ticket):
        delivery.close_cards(ticket, f"the ticket is now {ticket.state.replace('_', ' ')}")
    elif asks.EVIDENCE_KEY not in ask.question.evidence and not _recovery_owns(ask):
        evidence = delivery.gather(ticket)
        if not delivery.settle(ticket, evidence) and not evidence.unread:
            cards.take_over_card(ask, evidence)


def _classify_untouched(
    ctx: Context, tickets: list[Ticket], acted: set[int], *, dry_run: bool
) -> tuple[list[int], list[Verdict], list[Outcome]]:
    """A ticket that cannot be classified is named and skipped, so it never aborts recovery of the others."""
    walked: list[int] = []
    verdicts: list[Verdict] = []
    unclassifiable: list[Outcome] = []
    for ticket in tickets:
        if pass_spent():
            break
        walked.append(ticket.pk)
        if ticket.pk in acted:
            continue
        result = _refresh_then_classify(ticket, ctx, dry_run=dry_run)
        if isinstance(result, Unclassifiable):
            action = (
                "none: unclassifiable"
                if dry_run
                else owed_read.failed(ticket, "classify the ticket", result.reason, until=ctx.now + IDLE_GRACE)
            )
            unclassifiable.append(_outcome_of(ticket, "unclassifiable", result.reason, action))
        elif result is not None:
            verdicts.append(result)
    return walked, verdicts, unclassifiable


def _refresh_then_classify(ticket: Ticket, ctx: Context, *, dry_run: bool) -> Verdict | Unclassifiable | None:
    """A ticket whose recorded state cannot be refreshed is named like one that cannot be classified."""
    if wait := owed_read.waiting(ticket, ctx.now):
        return waiting_verdict(ticket, wait)
    if dry_run:
        return classify_or_skip(ticket, ctx)
    try:
        return _refreshed_and_classified(ticket, ctx)
    except Exception as exc:
        logger.exception("Started ticket %s could not be refreshed", ticket.pk)
        return Unclassifiable.of(ticket, exc)


def _refreshed_and_classified(ticket: Ticket, ctx: Context) -> Verdict | Unclassifiable | None:
    recovery.reset_completed(ticket)
    _drop_met_wait(ticket)
    ci_definition.chase(ticket)
    result = classify_or_skip(ticket, ctx)
    # A halt dispatched for the ticket keeps the budget it was counted against, so it cannot start over each sweep.
    halted = isinstance(result, Verdict) and result.kind is Kind.HALTED
    if not isinstance(result, Unclassifiable):
        owed_read.succeeded(ticket, "classify the ticket")
    if ticket.pk in ctx.remote_read and not halted:
        recovery.reset_completed(ticket, remote_readable=True)
    return result


def _drop_met_wait(ticket: Ticket) -> None:
    try:
        if lifted := waits.drop_met_wait(ticket):
            logger.info("Ticket %s: %s", ticket.pk, lifted)
    except Exception:
        logger.exception("Reading what the recorded wait of ticket %s names failed; the wait stays", ticket.pk)


def run() -> int:
    """The recovery-chain entry point: how many tickets the sweep acted on."""
    return len({outcome.ticket for outcome in sweep() if outcome.action and not outcome.action.startswith("none")})


def _action(verdict: Verdict, *, dry_run: bool) -> str:
    if verdict.kind is Kind.WAITING and verdict.unreadable and not dry_run:
        return run_in_window(
            lambda: drain.cool_remote(verdict),
            lambda text: text,
            "Cooling the remote of ticket %s failed",
            verdict.ticket.pk,
        )
    if not verdict.actionable:
        return f"none: {verdict.kind}"  # no write window: one per started ticket starved every other writer
    return _describe(verdict) if dry_run else _act(verdict)


def _act(verdict: Verdict) -> str:
    action = dispatch_outside_transaction(verdict, _dispatch)
    if verdict.kind is Kind.HALTED:
        _word_halt_card(verdict.ticket)
    return action


def _word_halt_card(ticket: Ticket) -> None:
    """Worded after the dispatch returns: a model turn must not hold the ticket's lease."""
    try:
        halts.word_halt_now(ticket)
    except Exception:
        logger.exception("Started-ticket sweep could not word the halt card of ticket %s", ticket.pk)


def _decided_as_cancel(verdict: Verdict) -> bool:
    return verdict.kind is Kind.CANCELLED or verdict.settles_on_evidence


def _dispatch(verdict: Verdict) -> str:
    cancel = _decided_as_cancel(verdict)
    with review_states(() if cancel or verdict.kind in {Kind.STRANDED, Kind.UNREADABLE} else (verdict.ticket,)):
        if verdict.kind is Kind.HALTED:
            return ladder.on_halt(verdict)
        if verdict.kind in {Kind.STRANDED, Kind.UNREADABLE}:
            return drain.run(verdict)
        if cancel:
            return ladder.on_cancel(verdict)
        if verdict.wait_ended and (held := _held_after_its_wait(verdict.ticket)):
            return f"none: its dated wait ended and {held}"
        return ladder.schedule(verdict)


def _held_after_its_wait(ticket: Ticket) -> str:
    issue = delivery.gather(ticket, confirm_merge=False).issue
    return ended_wait.keep_held(
        ticket, issue_open=issue is delivery.IssueState.OPEN, issue_closed=issue is delivery.IssueState.CLOSED
    )


def _describe(verdict: Verdict) -> str:
    if verdict.kind in {Kind.STRANDED, Kind.UNREADABLE}:
        return drain.describe(verdict)
    if verdict.kind is Kind.HALTED:
        return _describe_halt(verdict)
    if _decided_as_cancel(verdict):
        return _describe_cancel(verdict)
    if verdict.wait_ended:
        return f"would schedule {verdict.phase} if its issue is open and assigned to the factory alone"
    return f"would schedule {verdict.phase}"


def _describe_cancel(verdict: Verdict) -> str:
    evidence = delivery.gather(verdict.ticket, confirm_merge=False)
    if settled := delivery.describe(evidence):
        return settled
    if evidence.unread:
        return "would read the evidence again on the next tick"
    if verdict.settles_on_evidence and evidence.owes_merge_request:
        return "would open the merge request the forge's branch of this ticket owes"
    if verdict.settles_on_evidence:
        kept = evidence.work_kept_locally or evidence.unseen_work
        return "would ask the admin before the work only a checkout holds can go" if kept else f"none: {verdict.reason}"
    asked = asks.prior_ask(asks.ask_marker(verdict.ticket, asks.AskKind.CANCEL, verdict.anchor_pk))
    if asked is None and evidence.owner_choice:
        return f"would ask the owner (recommended {asks.DEFAULT_ANSWER[asks.AskKind.CANCEL]})"
    return f"would resume {verdict.phase}"


def _describe_halt(verdict: Verdict) -> str:
    if venue_halt.repeated(verdict):
        return f"would report a factory blocker: {ladder.BLOCKER_REASON}"
    if recovery.halt_cause(verdict)[0]:
        return "would recover automatically: re-run once if the run left nothing to judge, else park internally"
    if ladder.reruns_the_phase(verdict):
        return f"would re-run {verdict.phase} once: no attempt failed on the work"
    if settled := delivery.describe(delivery.gather(verdict.ticket, confirm_merge=False)):
        return settled
    if ladder.owes_investigation(verdict):
        return "would investigate: a debugging task on the failure, then ask the admin"
    return f"would ask the owner (recommended {asks.DEFAULT_ANSWER[asks.AskKind.HALT]})"


def _apply_answers(*, dry_run: bool) -> tuple[list[Outcome], set[int]]:
    outcomes: list[Outcome] = []
    acted: set[int] = set()
    for question in (
        DeferredQuestion.pending()
        .filter(dedupe_marker__startswith="needs-input:", parked_task__ticket__overlay="t3-teatree")
        .select_related("parked_task")
    ):
        if question.parked_task is None or not recovery.AccessQuestion.needs_input_access(question):
            continue
        ticket = question.parked_task.ticket
        if dry_run:
            action = f"would resolve access question #{question.pk} internally"
        else:
            action = run_in_window(
                lambda question=question: recovery.AccessQuestion.resolve_access(question),
                lambda text: text,
                "Resolving access question %s failed",
                question.pk,
            )
        acted.add(ticket.pk)
        outcomes.append(_outcome_of(ticket, "access", "the factory resolves access", action))
    for ask in asks.unapplied_answers():
        _apply_or_name(ask.question, (ask.ticket_pk,), outcomes, acted, dry_run=dry_run)
    for question, subjects in halts.core_halt_questions():
        if question.answered_at is not None:
            _apply_or_name(question, subjects, outcomes, acted, dry_run=dry_run)
    return outcomes, acted


def _apply_or_name(
    question: DeferredQuestion,
    subjects: tuple[int, ...],
    outcomes: list[Outcome],
    acted: set[int],
    *,
    dry_run: bool,
) -> None:
    """An answer that cannot be applied is named on its tickets, so it never stops the sweep of the others."""
    try:
        _apply(question, subjects, outcomes, acted, dry_run=dry_run)
    except Exception as exc:
        logger.exception("Applying the answer to question %s failed", question.pk)
        handled = {outcome.ticket for outcome in outcomes}
        named = Ticket.objects.filter(pk__in=subjects).exclude(pk__in=handled).order_by("pk")
        outcomes.extend(_outcome_of(ticket, "answered", "the owner answered", error_action(exc)) for ticket in named)
        acted.update(subjects)


def _recovery_owns(ask: asks.Ask) -> bool:
    """An operational halt card belongs to operational recovery, which supersedes it; every other card is ours."""
    return ask.kind is asks.AskKind.HALT and bool(recovery.question_cause(ask.question))


def _apply(
    question: DeferredQuestion,
    subjects: tuple[int, ...],
    outcomes: list[Outcome],
    acted: set[int],
    *,
    dry_run: bool,
) -> None:
    """Act on an answer for every subject still started and untouched since it was given."""
    eligible = [
        ticket
        for ticket in Ticket.objects.filter(pk__in=subjects).exclude(pk__in=acted).order_by("pk")
        if _answerable(ticket, question)
        and not _held_against(ticket, question)
        and ticket.pk not in applied_to(question)
    ]
    if not eligible:
        return
    verb = replies.named_answer(question)
    if verb is asks.Answer.IGNORE and not dry_run:
        eligible = [ticket for ticket in eligible if retire_may_proceed(ticket)]
        if not eligible:
            return
    acted.update(ticket.pk for ticket in eligible)
    if verb is None:
        action = coordinator_reply.hand_over(question, eligible, dry_run=dry_run)
        outcomes.extend(_answer_outcome(ticket.pk, action) for ticket in eligible)
        return
    if dry_run:
        action = f"would apply {verb} (question #{question.pk}: {question.answer_text.strip()[:80]!r})"
        outcomes.extend(_answer_outcome(ticket.pk, action) for ticket in eligible)
        return
    # An answer that would mint work reads the evidence first, outside the write window it is applied in.
    minting = verb is not asks.Answer.IGNORE
    evidence = {ticket.pk: delivery.gather(ticket) for ticket in eligible} if minting else {}
    outcomes.extend(starmap(_answer_outcome, _applied(question, eligible, subjects, evidence, verb)))


def _applied(
    question: DeferredQuestion,
    eligible: list[Ticket],
    subjects: tuple[int, ...],
    evidence: dict[int, delivery.Evidence],
    verb: asks.Answer,
) -> list[tuple[int, str]]:
    """Record each subject's action atomically; waiting subjects keep the shared answer available."""

    def apply() -> list[tuple[int, str]]:
        locked = DeferredQuestion.objects.select_for_update().get(pk=question.pk)  # select-for-update: caller-atomic
        if locked.applied_at is not None:
            return []
        done = applied_to(locked)
        subject_pks = [ticket.pk for ticket in eligible]
        locked_subjects = Ticket.objects.select_for_update()  # select-for-update: caller-atomic
        current = locked_subjects.filter(pk__in=subject_pks).order_by("pk")
        current = [ticket for ticket in current if ticket.pk not in done and _answerable(ticket, locked)]
        current = [ticket for ticket in current if not _held_against(ticket, locked)]
        for ticket in current if affirmative(locked) else ():
            waits.release_ticket_for_answer(ticket)
        applied = [
            (
                ticket.pk,
                ladder.apply_answer(
                    ticket,
                    replies.as_picked(verb, locked.answer_text),
                    phase=_phase(ticket),
                    source=locked,
                    evidence=evidence.get(ticket.pk),
                ),
            )
            for ticket in current
        ]
        if not applied:
            return []
        done.update(pk for pk, _ in applied)
        locked.evidence[APPLIED_TO] = sorted(done)
        remaining = Ticket.objects.filter(pk__in=subjects).exclude(pk__in=done)
        if not any(_answerable(ticket, locked) for ticket in remaining):
            locked.applied_at = timezone.now()
        locked.save(update_fields=["evidence", "applied_at"])
        return applied

    return run_in_window(
        apply,
        lambda text: [(ticket.pk, text) for ticket in eligible],
        "Applying the answer to question %s failed",
        question.pk,
        preflight=read_before_scheduling(
            [ticket for ticket in eligible if asks.read_answer(question.answer_text) is not asks.Answer.IGNORE]
        ),
    )


def _held_against(ticket: Ticket, question: DeferredQuestion) -> bool:
    """A recorded wait holds the ticket unless the answer itself moves the work on and was given after the wait."""
    if ticket.active_wait() is None:
        return False
    since = waits.held_since(ticket)
    answered = question.answered_at
    return not (affirmative(question) and since is not None and answered is not None and answered > since)


def _phase(ticket: Ticket) -> str:
    return phases.implied_phase(ticket) or ""


def _still_started(ticket: Ticket) -> bool:
    if ticket.role == Ticket.Role.AUTHOR:
        return ticket.state in AUTHOR_STARTED
    return bool(live_tickets(Ticket.objects.filter(reviewer_candidates(), pk=ticket.pk)))


def _answerable(ticket: Ticket, question: DeferredQuestion) -> bool:
    if not _still_started(ticket) or question.answered_at is None:
        return False
    if asks.read_answer(question.answer_text) is not asks.Answer.IGNORE and phases.implied_phase(ticket) is None:
        return False
    return not followed_by_a_task(ticket, question)


def _outcome(verdict: Verdict, action: str) -> Outcome:
    return _outcome_of(verdict.ticket, verdict.kind.value, verdict.notice, action)


def _outcome_of(ticket: Ticket, kind: str, reason: str, action: str) -> Outcome:
    return Outcome(ticket.pk, ticket.issue_url, ticket.state, kind, reason, action)


def _answer_outcome(ticket_pk: int, action: str) -> Outcome:
    ticket = Ticket.objects.get(pk=ticket_pk)
    return Outcome(ticket.pk, ticket.issue_url, ticket.state, "answered", "the owner answered", action)
