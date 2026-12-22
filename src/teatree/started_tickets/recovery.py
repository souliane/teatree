"""Bound operational repair by ticket and cause, keeping exhausted work internal."""

import datetime as dt
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from teatree.agent_sandbox import e2e_login_refusal, e2e_tenant
from teatree.agent_sandbox.e2e_tenant import CUSTOMER_UNCERTAIN, CUSTOMER_UNREAD
from teatree.agent_sandbox.env_scope import NOT_HANDED_SETTING
from teatree.brief_fencing.untrusted_text import fence, unfenced
from teatree.core.modelkit.owner_decision import AdminDecision, delegable_decision, owner_decision
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, TaskAttempt, Ticket, blocked_work
from teatree.core.models.answer_resumes import task_resumed_as_the_answer_lands
from teatree.core.models.approval_dial import auto_answer_by_policy
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError, NoPlanArtifactError, TaskMintRefusedError
from teatree.core.models.newest_task import newest_of
from teatree.core.models.task_handoff import schedule_resume
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets import asks, halts, handover, infrastructure, parks, phases, retry_mints
from teatree.started_tickets.parks import INTERRUPTION, RECOVERY_KEY, RecoveryState, states
from teatree.started_tickets.push_job import RETRY_COOLDOWN, PushJob
from teatree.ticket_intake.factory_instance import PARK_LABEL

if TYPE_CHECKING:
    from teatree.started_tickets.verdict import Verdict

TEST_LOGIN = "test_login"
E2E_CUSTOMER = "e2e_customer"
#: What each cause waits on: the refused login's value to change, the e2e customer to be read and named for certain.
ADMIN_WAITS: dict[str, Callable[[Ticket], bool]] = {
    TEST_LOGIN: partial(e2e_login_refusal.ticket_waits, cooldown=RETRY_COOLDOWN),
    E2E_CUSTOMER: partial(e2e_tenant.customer_waits, cooldown=RETRY_COOLDOWN),
}
_ADMIN_WAIT = "none: waiting on an admin; the {cause} failure is not tried again until an admin settles it"
MAX_ATTEMPTS = 3
ACCESS_GRANT = (
    "The factory serves forge reads without a person. Read any project's forge API with "
    't3 teatree forge_read <api-path> --why "<text>". '
    f"This run starts again with every test login the stores hold, in its environment; {NOT_HANDED_SETTING} names "
    "the ones left out. For a login, token or credential it still lacks, record it in your result as failure kind "
    "capability_missing with the remedy, send what a person must supply to the coordinator with "
    "agent_mailbox_send, and never ask a person. A test login the test site refuses is not missing: stop after "
    'that one refusal and follow the skill section "A refused e2e login is a password rotation until shown '
    'otherwise".'
)
OWNER_ROUTE = "owner_route"
_DEBUGGING_STOPPED = "\nDebugging stopped: "
#: A stop asking a person to act on the forge in their own name: no access grant answers it.
_PERSON_ACTS = re.compile(
    r"\b(?:close|re-?open|approve|merge|comment on|reply to|resolve|assign)\b.{0,160}?"
    r"\b(?:issues?|merge requests?|MRs?|pull requests?|PRs?|threads?|discussions?)\b",
    re.IGNORECASE | re.DOTALL,
)
_ACCESS_WORDS = re.compile(
    r"\b(?:tokens?|credentials?|logins?|passwords?|permissions?|access|secrets?|sign in)\b", re.IGNORECASE
)
logger = logging.getLogger(__name__)
_CAUSES = (
    (TEST_LOGIN, e2e_login_refusal.REFUSAL_WORDS),
    (E2E_CUSTOMER, f"{re.escape(CUSTOMER_UNCERTAIN)}|{re.escape(CUSTOMER_UNREAD)}"),
    ("push", r"push(?:\s+|_)(?:refused|failed|failure)|could not push"),
    (
        "remote",
        r"unreadable remote|remote.{0,160}(?:could not be read|cannot be read|unreadable)|could not read the remote",
    ),
    ("gate", r"gate[ _-](?:refusal|refused|denied)|(?:refused|denied|blocked) by (?:the |a )?gate"),
    ("capability", r"capability_missing|missing capability|venue.limit|no available harness among the candidates"),
    (
        "access",
        (
            r"missing access|access denied|permission denied|authentication failed|credentials? (?:missing|unavailable)"
            r"|no \w+ credential available"
        ),
    ),
    ("provisioning", r"provision(?:ing)?[ _-](?:failed|failure)|could not provision"),
    (
        "test_environment",
        r"test[ _-]environment.{0,100}(?:fail|unavailable|refused)|test[ _-]env[ _-](?:failed|failure)",
    ),
    (
        "checkout",
        r"checkout.{0,100}(?:fail|missing|not found|detached|is on branch|left the ticket)|branch moved since",
    ),
)


def operational_cause(text: str, *, source: str = "") -> str | None:
    """Recorded operational sources win; otherwise recognise the factory's own phrases, never quoted text."""
    source = {
        "recording_refused": "gate",
        FailureKind.CAPABILITY_MISSING.value: "capability",
        FailureKind.CREDENTIAL_MISSING.value: "access",
        FailureKind.PROVISION_FAILED.value: "provisioning",
        FailureKind.TEST_LOGIN_REFUSED.value: TEST_LOGIN,
    }.get(source, source)
    if source in {
        "push",
        "remote",
        "gate",
        "capability",
        "access",
        "provisioning",
        "test_environment",
        "checkout",
        INTERRUPTION,
        TEST_LOGIN,
        E2E_CUSTOMER,
    }:
        return source
    factory_words = unfenced(text)
    return next(
        (cause for cause, pattern in _CAUSES if re.search(pattern, factory_words, re.IGNORECASE | re.DOTALL)), None
    )


def question_cause(row: DeferredQuestion) -> str | None:
    if AccessQuestion.needs_input_access(row):
        return "access"
    evidence = row.evidence if isinstance(row.evidence, dict) else {}
    text = str(evidence.get("failure") or evidence.get("quoted") or row.question)
    return operational_cause(text, source=str(evidence.get("operational_cause") or evidence.get("failure_kind") or ""))


class AccessQuestion:
    """A credentials stop the sweep answers itself: which questions are one, and answering one."""

    @staticmethod
    def needs_input_access(row: DeferredQuestion) -> bool:
        """A credentials stop of a ticket of this overlay: the same population the sweep answers."""
        evidence = row.evidence if isinstance(row.evidence, dict) else {}
        return (
            row.dedupe_marker.startswith("needs-input:")
            and owner_decision(evidence.get("decision")) is AdminDecision.CREDENTIALS
            and OWNER_ROUTE not in evidence
            and row.parked_task is not None
            and row.parked_task.ticket.overlay == FACTORY_OVERLAY
        )

    @staticmethod
    @transaction.atomic
    def resolve_access(question: DeferredQuestion) -> str:
        if (waiting := task_resumed_as_the_answer_lands(question)) is None:
            return "none: access question already settled"
        ticket = Ticket.objects.select_for_update().get(pk=waiting.ticket_id)
        row = DeferredQuestion.objects.select_for_update().get(pk=question.pk)
        if not row.is_pending or not AccessQuestion.needs_input_access(row):
            return "none: access question already settled"
        state = dict(states(ticket).get("access") or {"retries": 0, "debugging": 0})
        if why := AccessQuestion._admin_answers(row.question, state):
            return AccessQuestion._to_admin(row, ticket, why)
        state["failure"] = row.question
        task = schedule_resume(waiting, answer=ACCESS_GRANT, question=row.question)
        state["retries"] += 1
        state["task"], state["task_kind"] = task.pk, "resume"
        action = f"resumed access question #{row.pk} in task {task.pk}"
        answered = auto_answer_by_policy(row, ACCESS_GRANT, resolver_id="factory")
        if answered is None:
            return "none: access question already settled"
        answered.audience = DeferredQuestion.Audience.INTERNAL
        answered.applied_at = timezone.now()
        answered.save(update_fields=["audience", "applied_at"])
        ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {"access": state}})
        logger.info(
            "who=factory ticket=%s question=%s cause=access when=%s",
            ticket.pk,
            row.pk,
            answered.answered_at.isoformat(),
        )
        return action

    @staticmethod
    def _admin_answers(question: str, state: RecoveryState) -> str:
        if _PERSON_ACTS.search(question) and not _ACCESS_WORDS.search(question):
            return "it asks a person to act on the forge in their own name"
        if state.get("retries") or state.get("parked"):
            return "the run stopped again after the factory's access answer"
        return ""

    @staticmethod
    def _to_admin(row: DeferredQuestion, ticket: Ticket, why: str) -> str:
        row.audience = DeferredQuestion.Audience.ADMIN_QUESTION
        row.evidence = {**(row.evidence if isinstance(row.evidence, dict) else {}), OWNER_ROUTE: why}
        row.save(update_fields=["audience", "evidence"])
        logger.info("who=factory ticket=%s question=%s cause=access route=admin why=%s", ticket.pk, row.pk, why)
        return f"asked the admin access question #{row.pk}: {why}"


def owner_question_problems(row: DeferredQuestion) -> list[str]:
    evidence = row.evidence if isinstance(row.evidence, dict) else {}
    factory_ask = row.dedupe_marker.startswith(asks.ASK_PREFIX)  # its decision is set by the factory, not chosen
    if not factory_ask and delegable_decision(owner_decision(evidence.get("decision"))):
        return []
    owned = factory_ask or AccessQuestion.needs_input_access(row) or halts.is_single_subject_core_halt(row)
    if not owned:
        return []
    return ["operational recovery belongs to the factory"] if question_cause(row) else []


def successful_tasks(ticket: Ticket) -> set[int]:
    return set(
        TaskAttempt.objects.effective()
        .filter(task__ticket=ticket, task__status=Task.Status.COMPLETED, outcome=TaskAttempt.Outcome.SUCCESS)
        .values_list("task_id", flat=True)
    )


def _landed_since_failure(ticket: Ticket) -> Callable[[RecoveryState], bool]:
    """A push that landed after recovery last acted proves the push path works again."""
    job = PushJob.latest(ticket.pk)
    finished = job.finished_at if job is not None and job.landed else None

    def landed(state: RecoveryState) -> bool:
        acted = dt.datetime.fromisoformat(state["after"]) - RETRY_COOLDOWN if state.get("after") else None
        return finished is not None and acted is not None and finished >= acted

    return landed


def reset_completed(ticket: Ticket, *, remote_readable: bool = False) -> None:
    if not states(ticket):
        return
    parks.release_settled(ticket, healed=_healed_by(ticket, remote_readable=remote_readable))
    parks.settle_published(ticket)
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        heals = _healed_by(locked, remote_readable=remote_readable)
        if healed := [
            cause for cause, state in states(locked).items() if not state.get("parked") and heals(cause, state)
        ]:
            ticket.merge_extra(pop_keys=[(RECOVERY_KEY, cause) for cause in healed])


def _healed_by(ticket: Ticket, *, remote_readable: bool) -> Callable[[str, RecoveryState], bool]:
    completed = successful_tasks(ticket)
    landed = _landed_since_failure(ticket)

    def healed(cause: str, state: RecoveryState) -> bool:
        # only a finished retry shows that the failure healed: a debugging task only looked into it, and a
        # resumed access run that stopped again also completes without having been given what it asked for
        return (
            (state.get("task") in completed and state.get("task_kind", "retry") == "retry")
            or (cause in parks.PUSH_CAUSES and landed(state))
            or (cause == "remote" and remote_readable)
        )

    return healed


def halt_cause(verdict: "Verdict", halt: str = "") -> tuple[str | None, str]:
    attempt = verdict.ticket.newest_task()
    latest = attempt.attempts.effective().order_by("-pk").first() if attempt else None
    parts = (halt or verdict.reason, latest.failure_kind if latest else "", latest.error if latest else "")
    detail = "\n".join(dict.fromkeys(filter(None, parts)))
    cause = operational_cause(detail, source=verdict.operational_source)
    if cause is None and latest:
        cause = operational_cause("", source=latest.failure_kind)
    if cause is None and attempt:
        for original, state in states(verdict.ticket).items():
            if state.get("task") != attempt.pk:
                continue
            # a run killed from outside never got to show whether the cause it was charged to healed
            if infrastructure.killed_from_outside(latest):
                return INTERRUPTION, detail
            inherited = str(state.get("failure") or "").partition(_DEBUGGING_STOPPED)[0]
            return original, f"{inherited}{_DEBUGGING_STOPPED}{detail}"
    return cause, detail


def _retry_after(verdict: "Verdict", state: RecoveryState, now: dt.datetime) -> dt.datetime:
    failed_at = verdict.push.finished_at if verdict.push else None
    after = (failed_at or now) + RETRY_COOLDOWN
    if "after" in state:
        previous = dt.datetime.fromisoformat(state["after"])
        return max(previous, after) if failed_at else previous
    return after


def _cool(ticket: Ticket, cause: str, detail: str) -> str:
    """The failure waits out the retry cooldown with no retry, investigation or park: its ticket waits on an owner."""
    state = dict(states(ticket).get(cause) or {"retries": 0, "debugging": 0})
    state["after"] = (timezone.now() + RETRY_COOLDOWN).isoformat()
    state["failure"] = detail
    ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {cause: state}})
    if cause in ADMIN_WAITS:
        return _ADMIN_WAIT.format(cause=cause)
    return f"none: waiting on its owner; the {cause} failure is tried again after the cooldown"


def _cooling(ticket: Ticket, cause: str) -> bool:
    """An admin wait is checked again only after its cooldown: the check reads the forge and the secret store."""
    after = states(ticket).get(cause, {}).get("after")
    return bool(after) and timezone.now() < dt.datetime.fromisoformat(after)


def drains_again(ticket: Ticket) -> bool:
    """A park on push causes alone reaches the drain again once its cooldown and its last refused push's passed.

    A park the checks refused never does: only a repair of the work lifts that refusal.
    """
    parked = {cause: state for cause, state in states(ticket).items() if state.get("parked")}
    if not parked or not parked.keys() <= set(parks.PUSH_CAUSES):
        return False
    if any(state.get("checks_refused") or _cooling(ticket, cause) for cause, state in parked.items()):
        return False
    job = PushJob.latest(ticket.pk)
    return job is None or not (job.cooling(set()) or _refused_by_the_checks(job))


def _refused_by_the_checks(push: PushJob | None) -> bool:
    return push is not None and push.refused_by_the_checks


def park(ticket: Ticket, cause: str, detail: str) -> str:
    """Stop the ticket internally on *cause*; a park on push causes alone still reaches the drain once per cooldown."""
    state = dict(states(ticket).get(cause) or {"retries": 0, "debugging": 0})
    state["parked"], state["failure"] = True, detail
    action = _park(ticket, cause, detail, state)
    ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {cause: state}})
    return action


class _ReadsFirstError(Exception):
    """Leaves the transaction: a retry is due whose reads of git and the forge have not run yet."""


def _reads_first() -> str | None:
    raise _ReadsFirstError


@dataclass(frozen=True, slots=True)
class ReadThenRetry:
    """A retry whose git and forge reads run outside the write transaction, once due; *read* returns the retry."""

    read: Callable[[], Callable[[], str | None]]


def recover(
    verdict: "Verdict",
    cause: str,
    detail: str,
    *,
    retry: Callable[[], str | None] | ReadThenRetry | None = None,
    owner_waits: bool = False,
) -> str:
    if (
        cause in parks.PUSH_CAUSES
        and not owner_waits
        and parks.settle_published(verdict.ticket, causes=parks.PUSH_CAUSES)
    ):
        return f"none: the {cause} cause is settled, the forge holds every commit of the branch"
    if not isinstance(retry, ReadThenRetry):
        return _recover(verdict, cause, detail, retry=retry, owner_waits=owner_waits)
    try:
        return _recover(verdict, cause, detail, retry=_reads_first, owner_waits=owner_waits)
    except _ReadsFirstError:
        prepared = retry.read()
    return _recover(verdict, cause, detail, retry=prepared, owner_waits=owner_waits)


def _waiting(ticket: Ticket, cause: str, detail: str, *, owner_waits: bool) -> str | None:
    """What a failure waiting on an admin or on the ticket's owner does now; ``None`` when it waits on nobody."""
    if (waits := ADMIN_WAITS.get(cause)) is not None and _cooling(ticket, cause):
        return _ADMIN_WAIT.format(cause=cause)
    if owner_waits or (waits is not None and waits(ticket)):
        return _cool(ticket, cause, detail)
    return None


@transaction.atomic
def _recover(
    verdict: "Verdict",
    cause: str,
    detail: str,
    *,
    retry: Callable[[], str | None] | None,
    owner_waits: bool,
) -> str:
    ticket = Ticket.objects.select_for_update().get(pk=verdict.ticket.pk)
    if (waiting := _waiting(ticket, cause, detail, owner_waits=owner_waits)) is not None:
        return waiting
    if ticket.tasks.filter(status__in=Task.Status.active()).exists():
        return "none: operational recovery is already running"
    if cause == INTERRUPTION:
        _uncharge_interrupted_run(ticket)
    if cause in ADMIN_WAITS:
        ticket.merge_extra(pop_keys=[(RECOVERY_KEY, cause)])
        return _retry(ticket, verdict.phase, detail) or f"none: the {cause} wait is settled; nothing was scheduled"
    recorded = states(ticket)
    state = dict(recorded.get(cause) or {"retries": 0, "debugging": 0})
    if state.get("parked"):
        return _push_parked(ticket, cause, detail, retry)
    now = timezone.now()
    state["after"] = _retry_after(verdict, state, now).isoformat()
    action = "none: operational recovery cooling down"
    if retry is not None and verdict.push is not None and verdict.push.only_waited_for_a_seat:
        action = _retry_waiting_push(verdict.push, retry)
    elif now >= dt.datetime.fromisoformat(state["after"]):
        if retry is None:
            action = _rerun_once_or_park(ticket, verdict.phase, cause, detail, state)
        elif _refused_by_the_checks(verdict.push) and not _investigated(ticket, state):
            # a push the checks refused is never pushed again unchanged: it is repaired first, three times at most
            state["checks_refused"] = True
            action = _debug_or_park(ticket, cause, detail, state)
        else:
            action = _retry_push(ticket, cause, detail, state, retry)
        state["after"] = (now + RETRY_COOLDOWN).isoformat()
    state["failure"] = detail
    ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {cause: state}})
    return action or "none: operational retry did not schedule work"


def _retry_waiting_push(job: PushJob, retry: Callable[[], str | None]) -> str | None:
    if (latest := PushJob.latest(job.ticket_id)) is not None and latest.id != job.id:
        return "none: this push was already retried"
    return retry()


def _push_parked(ticket: Ticket, cause: str, detail: str, retry: Callable[[], str | None] | None) -> str:
    """A parked push is tried again, spending no retry, whenever the drain may read its park again."""
    parked = f"none: parked after operational recovery ({cause})"
    if retry is None or not drains_again(ticket):
        return parked
    action = retry()
    state = dict(states(ticket)[cause])
    state["after"], state["failure"] = (timezone.now() + RETRY_COOLDOWN).isoformat(), detail
    ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {cause: state}})
    return action or parked


def _uncharge_interrupted_run(ticket: Ticket) -> None:
    """The cause a killed run was charged to keeps its budget but no longer halts the ticket on that run."""
    newest = ticket.newest_task()
    charged = {
        cause: {key: value for key, value in state.items() if key != "failure"}
        for cause, state in states(ticket).items()
        if cause != INTERRUPTION and newest is not None and state.get("task") == newest.pk and "failure" in state
    }
    if charged:
        ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: charged})


def _investigated(ticket: Ticket, state: RecoveryState) -> bool:
    """A finished investigation earns one more try of the push, which spends no retry."""
    return state.get("task_kind") == "debugging" and state.get("task") in successful_tasks(ticket)


def _retry_push(
    ticket: Ticket, cause: str, detail: str, state: RecoveryState, retry: Callable[[], str | None]
) -> str | None:
    """Push work again within the budget, then investigate, then park; a push never re-runs a phase."""
    investigated = _investigated(ticket, state)
    if state["retries"] >= MAX_ATTEMPTS and not investigated:
        return _debug_or_park(ticket, cause, detail, state)
    try:
        action = retry()
    except NoPlanArtifactError as exc:
        return _plan_first(ticket, cause, detail, exc, state)
    except InvalidTransitionError as exc:
        if waited := retry_mints.waits_out(exc):
            return waited
        action = f"retry refused: {exc}"
    state["retries"] += 0 if investigated else 1
    task = newest_of(ticket.tasks.filter(status__in=Task.Status.active()))
    if task is not None:
        state["task"], state["task_kind"] = task.pk, "retry"
    elif investigated:
        state.pop("task", None)
        state.pop("task_kind", None)
    return action


def _rerun_once_or_park(ticket: Ticket, phase: str, cause: str, detail: str, state: RecoveryState) -> str:
    """A phase stopped for an operational cause re-runs once only when it left nothing to judge; else it parks."""
    never = normalize_phase(phase or phases.implied_phase(ticket) or "") in infrastructure.NEVER_RE_RUN
    if never or state["retries"] >= 1 or not infrastructure.nothing_to_judge(ticket):
        state["parked"] = True
        return _park(ticket, cause, detail, state)
    try:
        action = _retry(ticket, phase, detail)
    except NoPlanArtifactError as exc:
        return _plan_first(ticket, cause, detail, exc, state)
    except InvalidTransitionError as exc:
        if waited := retry_mints.waits_out(exc):
            return waited
        action = f"retry refused: {exc}"
    state["retries"] += 1
    task = newest_of(ticket.tasks.filter(status__in=Task.Status.active()))
    if task is not None:
        state["task"], state["task_kind"] = task.pk, "retry"
    return action or "none: operational retry did not schedule work"


def _debug_or_park(ticket: Ticket, cause: str, detail: str, state: RecoveryState) -> str:
    if ticket.role != Ticket.Role.REVIEWER and state["debugging"] < MAX_ATTEMPTS:
        try:
            task = parks.investigate(ticket, cause, detail)
        except NoPlanArtifactError as exc:
            return _plan_first(ticket, cause, detail, exc, state)
        except InvalidTransitionError as exc:
            if waited := retry_mints.waits_out(exc):
                return waited
            detail = f"{detail}\ndebugging refused: {exc}"
        else:
            state["task"], state["task_kind"] = task.pk, "debugging"
            state["debugging"] += 1
            return f"scheduled debugging task {task.pk}"
    state["parked"] = True
    return _park(ticket, cause, detail, state)


def _plan_first(ticket: Ticket, cause: str, detail: str, refusal: NoPlanArtifactError, state: RecoveryState) -> str:
    """A never-planned ticket is planned, spending no retry; worked-on code is never sent back without an admin."""
    reason = f"Plan this ticket before it is retried ({refusal}).\n{fence('recorded failure', detail)}"
    try:
        task = retry_mints.plan_first(ticket, reason)
    except TaskMintRefusedError as refused:
        if waited := retry_mints.waits_out(refused):
            return waited
        state["parked"] = True
        return _park(ticket, cause, f"{detail}\nNo plan to retry on: {refusal}\nNo planning task: {refused}", state)
    return f"scheduled planning task {task.pk}: {refusal}"


def _retry(ticket: Ticket, phase: str, detail: str) -> str | None:
    task = handover.carry(ticket, lambda: phases.schedule(ticket, phase or phases.implied_phase(ticket) or ""))
    if task is None:
        return None
    task.execution_reason = f"Retry operational failure.\n{fence('recorded failure', detail)}\n{task.execution_reason}"
    task.save(update_fields=["execution_reason"])
    return f"retrying {task.phase} in task {task.pk}"


def _park(ticket: Ticket, cause: str, detail: str, state: RecoveryState) -> str:
    parked_task = ticket.newest_task()
    state["parked_at"] = timezone.now().isoformat()
    if blocking := parks.blocking_issue(ticket, parks.ticket_cards(ticket)):
        state["blocking_issue"] = blocking
    labels = (ticket.extra or {}).get("labels") or []
    label = next(
        (label for label in labels if re.search(r"(?:^|::)(?:parked|park|hold|on[-_ ]hold)$", label, re.IGNORECASE)),
        PARK_LABEL,
    )
    ticket.merge_extra(append_to_lists={"labels": [label]})
    ticket.append_context(parks.record_park_card(ticket, cause, detail, state, parked_task=parked_task))
    if parked_task is not None:
        blocked_work.request_landing(parked_task)
    return f"parked after operational recovery ({cause})"
