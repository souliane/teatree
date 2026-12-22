"""Record a planning envelope's plan as the ticket's ``PlanArtifact`` (and its rubric rows).

The sibling of :mod:`teatree.agents.fix_record_recorder`: one envelope channel, one
guarded model factory. It returns the refusal rather than raising it, because a plan
``PlanArtifact.record`` rejects is the PLANNER's failure — the caller lands it as a
FAILED ``TaskAttempt`` the requeue sweep can read, where an escaping exception would
strand the task CLAIMED with no attempt and no diagnostic.
"""

import logging
from collections.abc import Callable
from functools import partial

from teatree.agents.result_schema import AgentResultBlob
from teatree.config.repos_row import DeclaredReposError, DeclaredReposUnreadableError
from teatree.core.intake.rubric_from_issue import cover_issue_items
from teatree.core.intake.smoke_repository import bind_smoke_repository, is_smoke_run
from teatree.core.intake.ticket_checkout import (
    TargetHistoryUnreadableError,
    check_out_named_repos,
    planning_target_head,
    smoke_planning_target,
)
from teatree.core.intake.ticket_repos import (
    NAMED_BY_THE_PLAN,
    TicketRepos,
    plan_must_name_repos,
    record_ticket_repos,
    repos_without_live_checkout,
    undeclared_repos,
)
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, Ticket
from teatree.core.models.plan_adequacy import (
    ACCEPTANCE_CRITERIA_SECTION,
    declared_acceptance_criteria,
    is_valid_base_sha,
)
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.rubric_planning_rows import PLANNING_HOLD_MARKER
from teatree.core.provision.failure_question import CHECKOUT_RETRY, record_provision_failure_question
from teatree.utils.git_replay import asked

logger = logging.getLogger(__name__)

REPOS_NOT_NAMED = (
    "the plan names no repository: return `repos`, the list of the repositories this ticket changes "
    "(an empty list when it changes none). You decide them from the ticket and the code; "
    "the project the issue is filed in decides nothing."
)


def _named_repos(ticket: Ticket, result: AgentResultBlob, *, smoke: bool) -> tuple[list[str], str]:
    """The repositories the plan names, or why it is refused: none named where some must be, or an undeclared one."""
    named = result.get("repos")
    if not isinstance(named, list):
        return [], REPOS_NOT_NAMED if plan_must_name_repos(ticket) else ""
    if unknown := undeclared_repos(ticket, named):
        return [], f"the plan names repositories its overlay does not declare: {', '.join(map(repr, unknown))}"
    names = [str(name).strip() for name in named]
    if smoke:
        repos = TicketRepos.of(ticket)
        recorded = {repos.identity.canonical(name) for name in repos.names}
        if any(repos.identity.canonical(name) not in recorded for name in names):
            return [], f"the smoke plan must stay in its recorded repository ({', '.join(repos.names)})"
    return names, ""


def provision_planned_repositories(ticket: Ticket) -> None:
    if not (checked_out := check_out_named_repos(ticket)).ok:
        logger.warning("Ticket %s: provisioning the plan's repositories failed: %s", ticket.pk, checked_out.detail)
        record_provision_failure_question(ticket, checked_out.detail, retry=CHECKOUT_RETRY, work_in_flight=True)


def _check_out_smoke(ticket: Ticket) -> str:
    if not repos_without_live_checkout(ticket):
        return ""
    checked_out = check_out_named_repos(ticket)
    if missing := repos_without_live_checkout(ticket):
        return (
            f"{FailureKind.PROVISION_FAILED}: smoke checkout not proved for {', '.join(missing)}: {checked_out.detail}"
        )
    return ""


def _prepare_checkout(ticket: Ticket, result: AgentResultBlob, *, smoke: bool) -> tuple[list[str], str]:
    if smoke and not ticket.repos:
        bind_smoke_repository(ticket)
    if smoke and len(ticket.repos or []) != 1:
        return [], f"{FailureKind.PROVISION_FAILED}: a smoke ticket needs one recorded repository"
    return _named_repos(ticket, result, smoke=smoke)


def _smoke_checkout_and_base(ticket: Ticket, returned: object) -> tuple[str, str]:
    try:
        if refusal := _check_out_smoke(ticket):
            return "", refusal
        return _smoke_plan_base(ticket, returned)
    except DeclaredReposError as exc:
        return "", _declaration_refusal(exc)


def _plan_base(ticket: Ticket, returned: object, *, smoke: bool) -> tuple[str, str]:
    if smoke:
        return asked(f"smoke plan base:{ticket.pk}", partial(_smoke_checkout_and_base, ticket, returned))
    supplied = returned if isinstance(returned, str) and is_valid_base_sha(returned) else ""
    return supplied or asked(f"plan base:{ticket.pk}", partial(planning_target_head, ticket)), ""


def _smoke_plan_base(ticket: Ticket, returned: object) -> tuple[str, str]:
    supplied = returned if isinstance(returned, str) and is_valid_base_sha(returned) else ""
    target = smoke_planning_target(ticket)
    if target is None:
        return "", f"{FailureKind.PROVISION_FAILED}: could not verify the declared smoke checkout and its target head"
    if not supplied:
        return target.head, ""
    base = supplied.strip().lower()
    try:
        on_target = target.contains(base)
    except TargetHistoryUnreadableError as exc:
        return "", f"{FailureKind.PROVISION_FAILED}: {exc}"
    if not on_target:
        return "", "the smoke plan base_sha is outside the declared repository's target history"
    return base, ""


def _declaration_refusal(exc: DeclaredReposError) -> str:
    if isinstance(exc, DeclaredReposUnreadableError):
        return f"{FailureKind.PROVISION_FAILED}: {exc}"
    return f"the declared repositories must be corrected before this plan can be recorded: {exc}"


def _restated(earlier: dict, new: dict) -> dict:
    """*new* with every acceptance criterion *earlier* declares and *new* leaves out, carried over verbatim."""
    section = new.get(ACCEPTANCE_CRITERIA_SECTION)
    if not isinstance(section, dict):
        return new

    def items(adequacy: dict) -> list[tuple[object, tuple[str, ...]]]:
        content = (adequacy.get(ACCEPTANCE_CRITERIA_SECTION) or {}).get("content")
        raw = content if isinstance(content, list) else [content]
        return [
            (item, declared_acceptance_criteria({ACCEPTANCE_CRITERIA_SECTION: {"content": [item]}})) for item in raw
        ]

    own = items(new)
    stated = {text for _, texts in own for text in texts}
    missing = [item for item, texts in items(earlier) if texts and not stated.intersection(texts)]
    content = [*(item for item, _ in own), *missing]
    return {**new, ACCEPTANCE_CRITERIA_SECTION: {**section, "content": content}} if missing else new


def _checkout_and_base(ticket: Ticket, result: AgentResultBlob, *, smoke: bool) -> tuple[list[str], str, str]:
    """The repositories the plan names, its base commit, and the refusal that leaves both unused (``""`` for none)."""
    try:
        named, refusal = _prepare_checkout(ticket, result, smoke=smoke)
        base_sha, refusal = ("", refusal) if refusal else _plan_base(ticket, result.get("base_sha"), smoke=smoke)
    except DeclaredReposError as exc:
        return [], "", _declaration_refusal(exc)
    return named, base_sha, refusal


def record_returned_plan(
    task: Task,
    result: AgentResultBlob,
    *,
    phase: str,
    schedule_checkout: Callable[[], None] | None = None,
) -> str:
    """Record *result*'s plan; the refusal text, or ``""`` when recorded or not applicable."""
    plan_text = result.get("plan_text")
    if normalize_phase(phase or task.phase) != "planning" or not isinstance(plan_text, str) or not plan_text.strip():
        return ""
    task.ticket.refresh_from_db()
    smoke = is_smoke_run(task.ticket)
    named, base_sha, refusal = _checkout_and_base(task.ticket, result, smoke=smoke)
    if refusal:
        return refusal
    adequacy = result.get("adequacy")
    if isinstance(adequacy, dict) and PLANNING_HOLD_MARKER in task.execution_reason:
        earlier = PlanArtifact.objects.filter(ticket=task.ticket).order_by("-recorded_at", "-pk").first()
        adequacy = _restated(earlier.adequacy, adequacy) if earlier is not None else adequacy
    try:
        PlanArtifact.record(
            ticket=task.ticket,
            plan_text=plan_text,
            recorded_by=(task.session.agent_id or "").strip() or "planning",
            base_sha=base_sha,
            adequacy=adequacy if isinstance(adequacy, dict) else None,
        )
    except ValueError as exc:  # RubricError is a ValueError — a refused checklist lands the same way
        return str(exc)
    cover_issue_items(task.ticket)
    if smoke or not named or not record_ticket_repos(task.ticket, named, reason=NAMED_BY_THE_PLAN):
        return ""
    if schedule_checkout is None:
        provision_planned_repositories(task.ticket)
    else:
        schedule_checkout()
    return ""
