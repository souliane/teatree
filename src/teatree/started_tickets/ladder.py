"""Schedule started work; a halt is investigated once and then asked, and only an admin's answer restarts work.

The one automatic re-run left is for a halt whose attempts say nothing about the work (a venue limit, an SDK
timeout, no seat), at most once per phase until an admin answers, and never of coding.
"""

import logging
from collections.abc import Callable
from dataclasses import replace
from functools import partial

from django.db import transaction
from django.utils import timezone

from teatree.brief_fencing.untrusted_text import fence
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.intake.ticket_assessment import assessment_before_asking
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.modelkit.task_failure_taxonomy import VENUE_LIMITED
from teatree.core.models import ImplementedIssueMarker, Task, TaskAttempt, Ticket
from teatree.core.models.attempt_cap_lift import AttemptCapLiftError, grant_lift
from teatree.core.models.blocked_work import CHASE_AFTER
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError, TaskMintRefusedError
from teatree.core.models.question_repeat import reused_basis
from teatree.core.models.task_repair_queries import ticket_phase_iterations
from teatree.core.models.ticket_wanted_record import overrule
from teatree.started_tickets import (
    asks,
    coordinator_reply,
    delivery,
    halts,
    handover,
    infrastructure,
    investigation,
    owed_merge_request,
    owed_read,
    phases,
    recovery,
    replies,
    retry_mints,
    venue_halt,
    waits,
)
from teatree.started_tickets.blocker import Blocker
from teatree.started_tickets.halt_diagnostics import failure_lines, halt_excerpt, original_stall
from teatree.started_tickets.rounds import Rounds
from teatree.started_tickets.verdict import IDLE_GRACE, Anchor, Kind, Verdict

logger = logging.getLogger(__name__)

ESCALATION_TAG = "[factory-halt-escalation]"
#: Only an admin's own answer retires a ticket; a policy or an agent answering for them never does.
_FACTORY_RESOLVERS = frozenset({DeferredQuestion.ResolvedVia.POLICY, DeferredQuestion.ResolvedVia.AGENT})
BLOCKER_REASON = "the same venue limit repeated"
_REWORKABLE = Ticket.rework_source_states()


def schedule(verdict: Verdict) -> str:
    """Mint the implied phase; a refused mint is a halt, so it climbs the same ladder."""
    try:
        with verdict.ticket.read_git_before_scheduling():
            task = handover.carry(verdict.ticket, lambda: phases.schedule(verdict.ticket, verdict.phase))
    except InvalidTransitionError as exc:
        return retry_mints.waits_out(exc) or on_halt(verdict, halt=f"could not schedule {verdict.phase}: {exc}")
    if task is not None:
        return f"scheduled {task.phase} task {task.pk}"
    reason = waits.record_nothing_owed(verdict.ticket, verdict.phase, until=timezone.now() + IDLE_GRACE)
    return f"none: no review minted; {reason}"


def venue_limited(verdict: Verdict) -> bool:
    """The attempt failed because no reviewer could run here (venue limit or no harness), not because of the plan."""
    attempt = TaskAttempt.objects.filter(pk=verdict.anchor_pk).first()
    return attempt is not None and attempt.error.startswith(VENUE_LIMITED)


def reruns_the_phase(verdict: Verdict) -> bool:
    """One re-run of a halted phase, never coding, when no attempt since the admin's last answer judged the work."""
    phase = normalize_phase(verdict.phase)
    if (
        verdict.kind is not Kind.HALTED
        or phase in infrastructure.NEVER_RE_RUN
        or Rounds.of(verdict.ticket, phase).rerun_spent()
    ):
        return False
    anchor = Anchor.read(verdict.ticket)
    window = phases.phase_attempts(verdict.ticket, phase, since=anchor.at if anchor else None)
    return infrastructure.says_nothing_about_the_work(window)


def on_halt(verdict: Verdict, *, halt: str = "") -> str:
    """Halt, then one investigation, then the admin's card; nothing reworks, re-plans or restarts the count."""
    halt = halt or verdict.reason
    if early := _review_settled(verdict) or _blocked(verdict) or _operational(verdict, halt) or _decided(verdict):
        return early
    if Rounds.of(verdict.ticket, verdict.phase).contains(verdict.anchor_pk):
        return "this halted attempt was already re-run"
    if reruns_the_phase(verdict):
        return _rerun(verdict, halt)
    return _investigate_or_ask(verdict, halt)


def owes_investigation(verdict: Verdict) -> bool:
    """The report and the sweep's one answer; a venue limit has no defect to debug."""
    return not venue_limited(verdict) and _investigation_available(verdict.ticket)


def _investigation_available(ticket: Ticket) -> bool:
    return investigation.owed(ticket, Anchor.read(ticket))


def investigate_park(task: Task, reason: str, eligible: Callable[[Ticket, Task], bool]) -> bool:
    if not _investigation_available(task.ticket):
        return False
    evidence = delivery.gather(task.ticket)
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=task.ticket_id)
        if not eligible(ticket, task) or not _investigation_available(ticket):
            return False
        if _halt_settled_or_unread(ticket, evidence) or evidence.settlement is not None:
            return True
        return bool(investigation.start(ticket, reason))


def on_cancel(verdict: Verdict) -> str:
    """Decide a cancelled step from the evidence: settle what is done, carry on what is wanted, ask business calls."""
    ticket = verdict.ticket
    evidence = delivery.gather(ticket)
    if done := _settled_or_unread(ticket, evidence):
        return done
    if verdict.settles_on_evidence:
        return _keep_work(verdict, evidence) or _open_owed(verdict, evidence) or _wait_for_the_evidence(verdict)
    asked = asks.prior_ask(asks.ask_marker(ticket, asks.AskKind.CANCEL, verdict.anchor_pk))
    if asked is None and evidence.owner_choice:
        return ask(verdict, asks.AskKind.CANCEL, problem=verdict.reason, evidence=evidence)
    rounds = Rounds.of(ticket, verdict.phase)
    if rounds.rerun_spent():
        return recovery.park(ticket, "cancel", f"{verdict.reason}\nEvidence: {evidence.summary()}")
    task = _resume(ticket, verdict.phase, f"Carry the work on after a cancelled step.\nEvidence: {evidence.summary()}")
    if task is None:
        return "none: no task could be scheduled; the evidence is read again on the next tick"
    rounds.record(-verdict.anchor_pk)  # a task pk, kept apart from the attempt pks a halt records
    return f"resumed {verdict.phase} once in task {task.pk}: {evidence.missing_words()}"


def _keep_work(verdict: Verdict, evidence: delivery.Evidence) -> str:
    """Work that may exist only in a checkout stays until an admin's answer on the card lets it go."""
    if not evidence.work_kept_locally and not evidence.unseen_work:
        return ""
    unseen = "".join(f"; {where}" for where in evidence.unseen_work)
    problem = (
        f"{verdict.reason}. {evidence.missing_words().capitalize()}{unseen}. "
        "The factory keeps the ticket and its work until an admin says the work can go."
    )
    return ask(verdict, asks.AskKind.CANCEL, problem=problem, evidence=evidence)


def _open_owed(verdict: Verdict, evidence: delivery.Evidence) -> str:
    """A branch the forge holds with no request recorded gets its request opened; a refusal never holds the ticket."""
    if not evidence.owes_merge_request:
        return ""
    ticket = verdict.ticket
    card = owed_merge_request.refusal_card(ticket)
    if card is not None and card.answered_at is not None and card.applied_at is None:
        answer = replies.stated_answer(card.answer_text)
        if answer is not asks.Answer.REWORK:
            return _act_on_refusal_reply(verdict, card, investigate=answer is asks.Answer.INVESTIGATE)
        DeferredQuestion.objects.filter(pk=card.pk).update(applied_at=timezone.now())
    opened = owed_merge_request.open_owed(ticket, evidence.unshipped, title=evidence.title)
    acted = opened.words()
    if opened.refused:
        acted = f"{acted}; question #{owed_merge_request.ask_over_refusal(ticket, opened).pk}"
    return _wait_for_the_evidence(verdict, acted=acted)


def _act_on_refusal_reply(verdict: Verdict, card: DeferredQuestion, *, investigate: bool) -> str:
    """The run asked for starts on a ticket that can take it; otherwise the reply is the coordinator's to act on."""
    ticket = verdict.ticket
    if not (investigate and ticket.admits_implementing()):
        handed = coordinator_reply.hand_over(card, [ticket], dry_run=False)
        return _wait_for_the_evidence(verdict, acted=handed)
    reason = f"{ESCALATION_TAG} Investigate {ticket}.\n{card.evidence.get('failure', '')}"
    with transaction.atomic():
        task = handover.carry(ticket, lambda: ticket.schedule_implementing("debugging", reason=reason))
        DeferredQuestion.objects.filter(pk=card.pk).update(applied_at=timezone.now())
    return f"scheduled {task.phase} task {task.pk} on the refused merge request (question #{card.pk})"


def _wait_for_the_evidence(verdict: Verdict, *, acted: str = "") -> str:
    """Evidence that settles nothing yet is read again once per idle grace, not on every tick."""
    reason = f"{verdict.reason}; {acted or 'the evidence settles nothing yet'}"
    return f"none: {waits.renew_wait(verdict.ticket, reason, until=timezone.now() + IDLE_GRACE)}"


def _review_settled(verdict: Verdict) -> str:
    return "its PR settled; the reviewer ticket is retired" if phases.reviewer_settled(verdict.ticket) else ""


@transaction.atomic
def _blocked(verdict: Verdict) -> str:
    """A venue limit that repeated is the factory's to name, never the owner's to answer."""
    if not venue_halt.repeated(verdict):
        return ""
    attempt = TaskAttempt.objects.get(pk=verdict.anchor_pk)
    Blocker.write(verdict.ticket, phase=verdict.phase, attempt=attempt)
    halts.supersede(halts.core_halts_of(verdict.ticket), f"reported as a factory blocker: {BLOCKER_REASON}")
    return f"reported a factory blocker: {BLOCKER_REASON}"


def _operational(verdict: Verdict, halt: str) -> str:
    """An operational failure is operational recovery's; its cards are superseded by what recovery does."""
    cause, detail = recovery.halt_cause(verdict, halt)
    if not cause:
        return ""
    action = recovery.recover(verdict, cause, detail)
    halts.supersede(halts.core_halts_of(verdict.ticket), action)
    halts.supersede(
        list(
            DeferredQuestion.pending().filter(
                dedupe_marker__startswith=f"{asks.ASK_PREFIX}{verdict.ticket.pk}:{asks.AskKind.HALT}:"
            )
        ),
        action,
    )
    return action


def _decided(verdict: Verdict) -> str:
    """A dismissed card, or one whose answer named nothing to do, keeps the ticket stopped until an admin answers.

    A dismissed one is asked again a day on, as the blocked-work list does, so a stopped ticket is never left unchased.
    """
    decided = asks.prior_ask(asks.ask_marker(verdict.ticket, asks.AskKind.HALT, verdict.anchor_pk))
    if decided is None or (decided.dismissed_at is None and decided.applied_at is None):
        return ""
    if decided.dismissed_at is not None and timezone.now() - decided.dismissed_at >= CHASE_AFTER:
        DeferredQuestion.objects.filter(pk=decided.pk).release_markers()
        return ""
    return f"halted: question #{decided.pk} has no admin's answer to act on, so the ticket stays stopped"


def _settled_or_unread(ticket: Ticket, evidence: delivery.Evidence) -> str:
    return _settled_or_waiting(ticket, evidence, unread=evidence.unread)


def _halt_settled_or_unread(ticket: Ticket, evidence: delivery.Evidence) -> str:
    """A halt waits on a failed read its settlement depends on; an issue nobody could read never holds it back."""
    return _settled_or_waiting(ticket, evidence, unread=evidence.settlement_unread)


def _settled_or_waiting(ticket: Ticket, evidence: delivery.Evidence, *, unread: bool) -> str:
    if settled := delivery.settle(ticket, evidence):
        return settled
    step = "read delivery evidence"
    if unread:
        return owed_read.failed(ticket, step, evidence.summary(), until=timezone.now() + IDLE_GRACE)
    owed_read.succeeded(ticket, step)
    return ""


def _investigate_or_ask(verdict: Verdict, halt: str) -> str:
    """A halt earns one debugging task before the admin is asked."""
    ticket = verdict.ticket
    evidence = None
    unplanned = ""
    if owes_investigation(verdict):
        evidence = delivery.gather(ticket)
        try:
            if done := _halt_settled_or_unread(ticket, evidence) or _investigate(verdict, halt):
                return done
        except TaskMintRefusedError as refused:
            if waited := retry_mints.waits_out(refused):
                return waited
            unplanned = f"No planning task: {refused}."
    anchor = Anchor.read(ticket)
    attempt = TaskAttempt.objects.filter(pk=verdict.anchor_pk).first()
    detail = attempt.error.strip() if attempt and attempt.error.strip() else halt
    investigated = investigation.outcome(ticket, anchor)
    limited = venue_limited(verdict)
    describe = partial(
        _stopped,
        verdict.phase,
        venue_limit=limited,
        rerun=Rounds.of(ticket, verdict.phase).rerun_spent(),
        investigated=investigated,
    )
    stopped = describe(one_sentence(detail))
    if cause := recovery.operational_cause(stopped):
        return recovery.recover(verdict, cause, stopped)
    if ticket.role == Ticket.Role.REVIEWER:  # a colleague's review is never put to the admin
        return recovery.park(ticket, "review", stopped)
    kept = f"{_reported(ticket, anchor, investigated)}Its branch, plan and attempts are kept."
    asking = asks.Asking(
        verdict.anchor_pk or _newest_task_pk(ticket),
        " ".join(filter(None, (stopped, unplanned, kept))),
        timezone.now(),
        diagnostics="" if limited else original_stall(verdict, anchor, investigated),
        display=" ".join(filter(None, (describe(detail), unplanned, kept))),
        recommended=asks.Answer.REWORK if investigated is not None else None,
    )
    action = ask(verdict, asks.AskKind.HALT, problem=asking, evidence=evidence)
    _record_failure(verdict, stopped, unplanned)
    return action


def _record_failure(verdict: Verdict, stopped: str, unplanned: str) -> None:
    """The card's failure, from recorded fields only: the debugging task's own words never reach a classifier."""
    ticket = verdict.ticket
    question = asks.prior_ask(asks.ask_marker(ticket, asks.AskKind.HALT, verdict.anchor_pk or _newest_task_pk(ticket)))
    if question is None:
        return
    spend = _spend(ticket, verdict.phase)
    question.evidence["failure"] = "\n".join(filter(None, (stopped, unplanned, spend, *failure_lines(verdict))))
    question.save(update_fields=["evidence"])


def _spend(ticket: Ticket, phase: str, *, short: bool = False) -> str:
    attempts = phases.phase_attempts(ticket, phase)
    tokens = sum((attempt.input_tokens or 0) + (attempt.output_tokens or 0) for attempt in attempts)
    return (
        f"{len(attempts)} attempts, {tokens} tokens"
        if short
        else f"{len(attempts)} attempts so far, {tokens} tokens spent."
    )


def _admin_only(ticket: Ticket, answer: asks.Answer, *, phase: str, source: DeferredQuestion, context: str) -> str:
    """Ignore and lift act at once; a default on a halt card, or a rework nobody typed, leaves the ticket stopped."""
    if answer is asks.Answer.IGNORE:
        if _given_by_the_factory(source):
            return f"none: only an admin's own answer retires a ticket, so question #{source.pk} leaves it open"
        _ignore(ticket)
        return f"ignored the ticket (question #{source.pk})"
    if answer is asks.Answer.LIFT:
        return _lift(ticket, phase, source, context)
    if source.resolved_via == DeferredQuestion.ResolvedVia.POLICY and _is_halt_card(source):
        return f"none: question #{source.pk} has no admin's answer, so the halted ticket stays stopped"
    if not _admin_stated(answer, source) and answer is asks.Answer.REWORK and ticket.role != Ticket.Role.REVIEWER:
        return f"none: question #{source.pk} has no admin's answer naming a new plan, so the ticket stays stopped"
    return ""


#: The answers that resume or plan the work again; only an admin's own such answer overrules the check.
_CARRY_ON_ANSWERS = frozenset({asks.Answer.RESUME, asks.Answer.REWORK})


def admin_carries_on(answer: asks.Answer, source: DeferredQuestion) -> bool:
    """An admin typed an answer that resumes or plans the work, through an admin channel, never a default."""
    return (
        answer in _CARRY_ON_ANSWERS
        and source.resolved_via in DeferredQuestion.ADMIN_ANSWER_CHANNELS
        and not _given_by_the_factory(source)
        and _admin_stated(answer, source)
    )


def _given_by_the_factory(source: DeferredQuestion) -> bool:
    """A reused answer counts as whoever gave the earlier one, so an admin's own words are never read as an agent's."""
    resolved_via = source.resolved_via
    if resolved_via == DeferredQuestion.ResolvedVia.AGENT and (basis := _reused_answer(source)) is not None:
        resolved_via = basis.resolved_via
    return resolved_via in _FACTORY_RESOLVERS


def _reused_answer(source: DeferredQuestion) -> DeferredQuestion | None:
    return reused_basis(source)


def _admin_stated(answer: asks.Answer, source: DeferredQuestion) -> bool:
    """The admin typed this option: not a policy default, and not an option picked out of other words."""
    policy = source.resolved_via == DeferredQuestion.ResolvedVia.POLICY
    return not policy and replies.stated_answer(source.answer_text) is answer


def _is_halt_card(question: DeferredQuestion) -> bool:
    ask = asks.parse_ask(question)
    return ask is not None and ask.kind is asks.AskKind.HALT


def _lift(ticket: Ticket, phase: str, source: DeferredQuestion, context: str) -> str:
    """The admin's own lift: the halted window keeps its count, so the cap applies again after the extra round."""
    anchor = Anchor.read(ticket)
    spent = len(ticket_phase_iterations(ticket.pk, phase, since=anchor.at if anchor else None))
    try:
        lift = grant_lift(ticket, phase, card=source, spent=spent)
    except AttemptCapLiftError as exc:
        return f"none: {exc} (question #{source.pk})"
    task = _resume(ticket, phase, context)
    resumed = f" in task {task.pk}" if task is not None else ""
    return f"lifted {phase} to {lift.ceiling} attempts for {lift.admin}{resumed} (question #{source.pk})"


def _reported(ticket: Ticket, anchor: Anchor | None, investigated: investigation.Outcome | None) -> str:
    """What the investigation wrote, fenced: it is shown on the card and never classified or obeyed."""
    found = investigation.report(ticket, anchor) if investigated is not None else ""
    return f"The debugging task reported:\n{fence('debugging task report', found)}\n" if found else ""


@transaction.atomic
def _investigate(verdict: Verdict, halt: str) -> str:
    """A refused debugging mint answers ``""`` or the wait's answer; a refused planning mint raises for the card."""
    ticket = verdict.ticket
    reason = "\n".join(
        (
            (
                f"{ESCALATION_TAG} Investigate {ticket.issue_url or ticket}: {verdict.phase} halted on the repair "
                "budget. Find and fix the cause; the admin is asked what to do next once you finish."
            ),
            *halt_excerpt(verdict, halt),
        )
    )
    return investigation.start(ticket, reason)


def _stopped(
    phase: str, failure: str, *, venue_limit: bool, rerun: bool, investigated: investigation.Outcome | None
) -> str:
    if venue_limit:
        return (
            f"The {phase} venue cannot run the checks it needs: {failure} "
            "A different plan cannot fix that, so the ticket was not sent back."
        )
    if investigated is investigation.Outcome.UNDECIDED:
        return f"The factory ran a debugging task on {phase}, and it could not decide what to do: {failure}"
    if investigated is investigation.Outcome.FIXED:
        return f"The factory ran a debugging task on {phase} after it stopped: {failure}"
    if rerun:
        return (
            f"The factory re-ran {phase} once after a failure that says nothing about the work, "
            f"and it stopped again: {failure}"
        )
    return f"{phase.capitalize()} stopped on the repair budget: {failure}"


def ask(
    verdict: Verdict,
    kind: asks.AskKind,
    *,
    problem: str | asks.Asking,
    evidence: delivery.Evidence | None = None,
) -> str:
    ticket = verdict.ticket
    anchor_pk = verdict.anchor_pk or _newest_task_pk(ticket)
    question = asks.prior_ask(asks.ask_marker(ticket, kind, anchor_pk))
    if question is None:
        evidence = evidence or delivery.gather(ticket)
        if done := _halt_settled_or_unread(ticket, evidence):
            return done
        if (assessment := assessment_before_asking(ticket)) is None:
            return "not asked yet: the check before asking runs first"
        request = asks.Asking(anchor_pk, problem, timezone.now()) if isinstance(problem, str) else problem
        asking = replace(
            request,
            material=_material(verdict, kind),
            spend=_spend(ticket, verdict.phase, short=True) if kind is asks.AskKind.HALT else "",
            assessment=assessment,
        )
        question = asks.record_evidenced_ask(ticket, kind, asking, evidence=evidence)
    if question.answered_at is not None and question.resolved_via == DeferredQuestion.ResolvedVia.AGENT:
        halts.supersede(halts.core_halts_of(ticket), f"answered question #{question.pk} from the owner's answer")
        return f"not asked again: question #{question.pk} takes the owner's earlier answer {question.answer_text!r}"
    halts.supersede(halts.core_halts_of(ticket), f"asked the owner in question #{question.pk}")
    recommended = asks.default_answer(kind, recommended=str(question.evidence.get(asks.RECOMMENDED_KEY) or ""))
    return f"asked the owner (question #{question.pk}, recommended {recommended})"


def _material(verdict: Verdict, kind: asks.AskKind) -> tuple[tuple[str, str], ...]:
    """What would make the owner's earlier answer stale: the ticket's state, the phase and the failure signature.

    Only a halt anchored on a failed attempt has a signature; any other card is matched on its own words.
    """
    attempt = TaskAttempt.objects.filter(pk=verdict.anchor_pk).first() if kind is asks.AskKind.HALT else None
    if attempt is None or not attempt.error_fingerprint:
        return ()
    signature = f"{attempt.error_fingerprint[:12]} ({attempt.failure_kind or 'unclassified'})"
    return (("ticket state", str(verdict.ticket.state)), ("phase", verdict.phase), ("failure", signature))


def apply_answer(
    ticket: Ticket,
    answer_text: str,
    *,
    phase: str,
    source: DeferredQuestion,
    evidence: delivery.Evidence | None = None,
) -> str:
    """Act on an admin's answer; only a named option plans, and work the *evidence* calls done is settled.

    The only home of a re-plan and of a restarted attempt count, and only for an answer the admin stated: a
    policy or picked answer never reworks and never restarts the count.
    """
    answer = asks.read_answer(answer_text)
    if answer is None:
        return f"none: the reply to question #{source.pk} names no option, so nothing was planned"
    context = (
        f"Answer to question #{source.pk}: {answer_text.strip()}\n"
        f"Failure: {source.evidence.get('failure') or source.evidence.get('quoted') or source.question}"
    )
    by_default = not _admin_stated(answer, source)
    if early := _admin_only(ticket, answer, phase=phase, source=source, context=context):
        return early
    if admin_carries_on(answer, source):
        overrule(ticket, by=f"question #{source.pk}")
    if evidence is not None and (settled := delivery.settle(ticket, evidence)):
        return f"{settled} instead of {answer} (question #{source.pk})"
    if ticket.role == Ticket.Role.REVIEWER or answer is asks.Answer.RESUME:
        task = _resume(ticket, phase, context)
        if task is not None and not by_default:
            Anchor.write(ticket, phase=phase, via=f"answer:{answer}")
            if answer is asks.Answer.REWORK:
                Rounds.of(ticket, phase).reset()
        return f"resumed {phase}" + (f" in task {task.pk}" if task is not None else "; no review minted")
    if answer is asks.Answer.INVESTIGATE:
        reason = f"{ESCALATION_TAG} Investigate {ticket}.\n{context}"
        task = handover.carry(ticket, lambda: ticket.schedule_implementing("debugging", reason=reason))
        if not by_default:
            Anchor.write(ticket, phase=phase, via=f"answer:{answer}")
        return f"scheduled debugging task {task.pk}"
    task = _replan(ticket, f"{ESCALATION_TAG} Re-plan {ticket}.\n{context}")
    Rounds.of(ticket, phase).reset()
    Anchor.write(ticket, phase=phase, via=f"answer:{answer}")
    return f"scheduled {task.phase} task {task.pk}"


@transaction.atomic
def _rerun(verdict: Verdict, halt: str) -> str:
    """The one automatic re-run of a phase whose attempts say nothing about the work; the count is not restarted."""
    ticket = verdict.ticket
    ticket.refresh_from_db()
    rounds = Rounds.of(ticket, verdict.phase)
    if rounds.contains(verdict.anchor_pk) or rounds.rerun_spent():
        return "this halted attempt was already re-run"
    reason = "\n".join(
        (
            (
                f"{ESCALATION_TAG} Re-run {verdict.phase} once on {ticket.issue_url or ticket}: it halted, but no "
                "attempt failed on the work itself, so the ticket keeps its state and its work."
            ),
            *halt_excerpt(verdict, halt),
        )
    )
    try:
        task = _resume(ticket, verdict.phase, reason)
    except InvalidTransitionError as refused:
        if waited := retry_mints.waits_out(refused):
            return waited
        raise
    if task is None:
        return "no review minted; nothing scheduled"
    rounds.record(verdict.anchor_pk)
    halts.supersede(halts.core_halts_of(ticket), f"re-ran {verdict.phase} in task {task.pk}")
    logger.info("Ticket %s re-ran %s once in task %s: %s", ticket.pk, verdict.phase, task.pk, halt)
    return f"re-ran {verdict.phase} once in task {task.pk}: no attempt failed on the work"


def _resume(ticket: Ticket, phase: str, reason: str) -> Task | None:
    with ticket.read_git_before_scheduling(), transaction.atomic():
        task = handover.carry(ticket, lambda: phases.schedule(ticket, phase))
        if task is not None:
            task.execution_reason = f"{reason}\n{task.execution_reason}"
            task.save(update_fields=["execution_reason"])
    return task


def _replan(ticket: Ticket, reason: str) -> Task:
    with transaction.atomic():
        if ticket.state in _REWORKABLE:
            ticket.rework()
            ticket.save()
        return handover.carry(
            ticket, lambda: create_phase_task(ticket, phase="planning", agent_id="planning", reason=reason)
        )


def _ignore(ticket: Ticket) -> None:
    """IGNORED drops the ticket's claim, so a DECLINED marker keeps intake off it."""
    with transaction.atomic():
        # Before the transition: IGNORED completes a claim still in flight, and a completed marker is never rewritten.
        ImplementedIssueMarker.objects.decline(ticket.issue_url, ticket.overlay, ticket=ticket)
        ticket.ignore()
        ticket.save()


def _newest_task_pk(ticket: Ticket) -> int:
    newest = ticket.newest_task()
    return newest.pk if newest else 0
