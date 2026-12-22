"""Which earlier session a headless task continues, and which session its honesty escalation answers to."""

from django.db.models import Q, QuerySet

from teatree.agents.harness_registry import starts_a_cli_child
from teatree.core.answering.answer_waits import tasks_an_answer_will_resume
from teatree.core.modelkit.conversation_end import lost_conversation_id
from teatree.core.modelkit.session_ids import SERVER_SESSION_ID_RE
from teatree.core.modelkit.task_failure_taxonomy import MISSING_CONVERSATION_PHRASE
from teatree.core.models import HonestyEscalation, IssuedSession, Task, TaskAttempt, Ticket
from teatree.core.models.honesty_escalation import EscalationSubject
from teatree.core.models.task_attempt import PARK_ERROR_Q
from teatree.core.models.task_cancel_source import operator_cancel_q
from teatree.core.models.task_lineage import ancestor_tasks

LINEAGE_HARNESS = "claude_sdk"
_LINEAGE_HARNESSES = (LINEAGE_HARNESS, "")
_LOST_SESSIONS_KEY = "lost_conversations"


def continuation_source(task: Task) -> Task | None:
    """The task whose conversation *task* continues, read off its stored discriminator."""
    if task.session_continuation == Task.SessionContinuation.SELF:
        return task
    if task.session_continuation == Task.SessionContinuation.PARENT:
        return task.parent_task
    return None


def resumable_lineage(task: Task) -> list[Task]:
    """The chain of conversations *task* may continue, nearest first.

    SELF yields the row itself — a retry that reopened it in place continues its own last
    attempt, which its unchanged ``parent_task`` can never reach.
    """
    lineage: list[Task] = []
    seen: set[int] = set()
    current = continuation_source(task)
    while current is not None and current.pk is not None and int(current.pk) not in seen:
        seen.add(int(current.pk))
        lineage.append(current)
        current = continuation_source(current)
    return lineage


def resume_session_id(task: Task, *, harness: str = "") -> str:
    return _live_session(task, resumable_lineage(task), harness=harness)


def resume_or_issue(task: Task, *, harness: str = "", fresh: bool = False) -> tuple[str | None, str | None]:
    """The session *task* resumes, else on the CLI lineage one the worker issues to it now: ``(resume, session_id)``."""
    if not fresh and (resume := resume_session_id(task, harness=harness)):
        return resume, None
    return None, IssuedSession.objects.issue(task) if starts_a_cli_child(harness) else None


def remember_lost_conversation(task: Task, session_id: str) -> None:
    task.ticket.merge_extra(append_to_lists={_LOST_SESSIONS_KEY: [session_id]})


def conversations_open_work_resumes() -> frozenset[str]:
    """The sessions issued to an unfinished task's lineage, or one an answer will resume, on any lane: kept."""
    open_tasks = Task.objects.filter(status__in=Task.Status.active()).select_related("parent_task")
    resumers = [*open_tasks, *tasks_an_answer_will_resume()]
    lineages = [kin for task in resumers for kin in (task, *ancestor_tasks(task))]
    return frozenset(IssuedSession.objects.issued_to(lineages))


def _live_session(task: Task, lineage: list[Task], *, harness: str) -> str:
    lost = _lost_session_ids([task, *lineage])
    issued = IssuedSession.objects.issued_to([task, *ancestor_tasks(task)]) if starts_a_cli_child(harness) else None
    for current in lineage:
        session_ids = [session_id for session_id in _session_uuids(current, harness=harness) if session_id not in lost]
        if issued is not None:
            session_ids = [s for s in session_ids if s in issued and not _started_by_another_harness(s, harness)]
        if session_ids:
            return session_ids[0]
    return ""


def _lost_session_ids(tasks: list[Task]) -> set[str]:
    """Gone sessions stay gone across sibling continuations as well as retries of the same task."""
    kept = Ticket.objects.filter(pk__in={task.ticket_id for task in tasks}).values_list(
        f"extra__{_LOST_SESSIONS_KEY}", flat=True
    )
    lost = {value for values in kept if isinstance(values, list) for value in values if isinstance(value, str)}
    errors = TaskAttempt.objects.effective().filter(task__in=tasks, error__icontains=MISSING_CONVERSATION_PHRASE)
    return lost | (set(map(lost_conversation_id, errors.values_list("error", flat=True))) - {""})


def lineage_skill_loads(task: Task, session_id: str) -> list[str]:
    """Skills *task*, or a task it descends from, loaded in *session_id*: a sibling's loads are not its own."""
    return TaskAttempt.objects.filter(task__in=[task, *ancestor_tasks(task)]).skill_loads_in_session(session_id)


def _started_by_another_harness(session_id: str, harness: str) -> bool:
    return (
        TaskAttempt.objects.exclude(selected_harness__in=_lane_names(harness))
        .filter(agent_session_id=session_id)
        .exists()
    )


def _lane_names(harness: str) -> tuple[str, ...]:
    """The ``selected_harness`` values *harness*'s attempts carry; the Claude lane's include the unnamed default."""
    return _LINEAGE_HARNESSES if harness in _LINEAGE_HARNESSES else (harness,)


def honesty_subject(task: Task) -> EscalationSubject | None:
    return HonestyEscalation.first_active_subject(_lineage_subjects(task))


def _lineage_subjects(task: Task) -> list[EscalationSubject]:
    own = task.session.agent_id if task.session_id else ""
    subjects = [EscalationSubject(own, int(task.pk))]
    for ancestor in ancestor_tasks(task):
        subjects.extend(EscalationSubject(session_id, int(ancestor.pk)) for session_id in _session_uuids(ancestor))
    return subjects


def attempts_that_ran(task: Task) -> "QuerySet[TaskAttempt]":
    """*task*'s attempts, newest first, without the parks and cancels that carry no session: those ran nothing."""
    return (
        task.attempts.effective().exclude((PARK_ERROR_Q | operator_cancel_q()) & Q(agent_session_id="")).order_by("-pk")
    )


def _session_uuids(task: Task, *, harness: str = "") -> list[str]:
    attempts = attempts_that_ran(task)
    if harness:
        attempts = attempts.filter(selected_harness__in=_lane_names(harness))
    last_attempt = attempts.first()
    attempt_session = last_attempt.agent_session_id if last_attempt else ""
    # ``Session.agent_id`` predates the open harness registry and belongs to the
    # Claude SDK lineage. New harnesses record their typed session exclusively on
    # TaskAttempt; forwarding this legacy UUID would resume the wrong provider.
    agent_id = task.session.agent_id if task.session_id and harness in _LINEAGE_HARNESSES else ""
    return [session_id for session_id in (attempt_session, agent_id) if SERVER_SESSION_ID_RE.match(session_id)]
