"""One event: an attempt ends in a failure kind an earlier attempt of its ticket phase ended in during the last day.

The failures are counted by ``attempts_of_kind``, the same count the requeue sweep halts on, so the triage opens exactly
when the sweep stops retrying. A lifecycle span records the repeat, and once the kind's retries are spent one triage
task hands the facts to a model. A failure no rule names is shown to the decision model, for the record, as it is
recorded.
"""

import logging
from contextlib import contextmanager
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from teatree.agents.data_fence import clean_line, data_rule, fenced
from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.modelkit.task_failure_taxonomy import NON_REPAIR_KINDS, FailureKind, classify_failure, retries_spent
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.failure_not_work import spent_credential
from teatree.core.models.task_enqueue import TaskEnqueueError, enqueue_phase_task
from teatree.core.models.task_repair_queries import attempts_of_kind, inside_repeat_window
from teatree.core.models.ticket import Ticket
from teatree.core.repair_loop import STALL_REPEAT_THRESHOLD
from teatree.core.telemetry.admission import LifecycleEvent, record_lifecycle_event

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import datetime

    from django.db.models import QuerySet

    from teatree.core.models.task_attempt import TaskAttempt

logger = logging.getLogger(__name__)

EVENT_KIND = "ticket.failure_repeated"
TRIAGE_MARKER = "repeat-failure-triage"
_SHOWN_ATTEMPTS = 5
ERRORS_LABEL = "ATTEMPT ERRORS"
_ERROR_EXCERPT = 300

_BRIEF = """\
{marker}
Ticket {ticket_id} ended {count} attempts of its {phase} phase in the last 24 hours with the same failure kind "{kind}".
Do NOT retry the ticket's work. Find out why the same failure repeats, then do exactly one of three things.
Facts (read them, do not trust this summary):
- the failed attempts, newest first. {data_rule}
{attempts}
- the same kind on other tickets in the last 24 hours: {others}
- telemetry: call the MCP tool telemetry_rows(stream="lifecycle", ticket_id={ticket_id}, hours=24); also \
stream "skill" for this ticket, and stream "gate" (it has no ticket filter)
- the owner's recorded orders close this brief; act only inside them
Choose one:
A. FIX: the failure is a step the agent can do itself (for example a missing receipt: run the named command, \
commit, record). Do it on the ticket's branch, then re-queue the failed phase once.
B. WIDEN A ROUTE: the gate or the route is wrong for this kind of work and a recorded owner order covers the \
change. Make the smallest change, in a merge request, and say which order covers it.
C. FILE: neither applies. File one ticket with the evidence and stop: no more retries, and record no wait on the \
failing ticket. The factory then asks an admin for a compromise on it in plain words.
End with: which of A, B, C; the evidence; what you changed.
"""


@contextmanager
def failure_recording_time(attempt: "TaskAttempt", using: str, *, writes_outcome: bool) -> "Iterator[datetime | None]":
    """Give failed outcomes of one ticket the same recording and commit order."""
    if not writes_outcome or attempt.outcome not in attempt.FAILED_OUTCOMES:
        yield None
        return
    with transaction.atomic(using=using):
        Ticket.objects.using(using).select_for_update(no_key=True).values_list("pk", flat=True).get(
            pk=attempt.task.ticket_id
        )
        latest = (
            type(attempt)
            .objects.using(using)
            .filter(task__ticket_id=attempt.task.ticket_id)
            .aggregate(last=Max("outcome_recorded_at"))["last"]
        )
        now = timezone.now()
        yield now if latest is None or now > latest else latest + timedelta(microseconds=1)


def _same_kind_elsewhere(attempt: "TaskAttempt", kind: str) -> "QuerySet[TaskAttempt]":
    """Context for the brief only: it decides nothing, the phase count does."""
    return inside_repeat_window(type(attempt).objects.filter(failure_kind=kind), through=attempt).exclude(
        task__ticket=attempt.task.ticket_id
    )


def _brief(attempt: "TaskAttempt", kind: str, phase_failures: "list[TaskAttempt]") -> str:
    return _BRIEF.format(
        marker=TRIAGE_MARKER,
        ticket_id=attempt.task.ticket_id,
        count=len(phase_failures),
        phase=attempt.task.phase,
        kind=kind,
        data_rule=data_rule(ERRORS_LABEL),
        attempts=fenced(
            ERRORS_LABEL,
            "\n".join(
                f"attempt {failed.pk} (task {failed.task_id}, {failed.task.phase}, "
                f"ended {failed.ended_at or failed.started_at:%Y-%m-%d %H:%MZ}): "
                f"{clean_line(failed.error, _ERROR_EXCERPT)}"
                for failed in reversed(phase_failures[-_SHOWN_ATTEMPTS:])
            ),
        ),
        others=", ".join(
            map(str, sorted(set(_same_kind_elsewhere(attempt, kind).values_list("task__ticket_id", flat=True))))
        )
        or "none",
    )


def record_repeat_failure(attempt: "TaskAttempt") -> None:
    kind = classify_failure(attempt.error)
    if attempt.outcome not in attempt.FAILED_OUTCOMES or kind in NON_REPAIR_KINDS:
        return
    if kind == FailureKind.UNCLASSIFIED:
        get_resolver(RULE_DECIDED)("failure_family", attempt)
    if spent_credential(attempt.error):
        return
    phase_failures = attempts_of_kind(attempt.task, kind, through=attempt)
    repeats = len(phase_failures)
    if repeats < STALL_REPEAT_THRESHOLD or attempt not in phase_failures:
        return
    ticket = Ticket.objects.get(pk=attempt.task.ticket_id)
    record_lifecycle_event(
        LifecycleEvent(
            kind=EVENT_KIND,
            entity_id=attempt.pk,
            ticket_id=ticket.pk,
            task_id=attempt.task_id,
            cause=kind,
        )
    )
    if ticket.role != Ticket.Role.AUTHOR or ticket.state in Ticket.finished_states():
        return
    if not retries_spent(kind, failures=repeats):
        return
    try:
        enqueue_phase_task(
            ticket=ticket,
            phase="debugging",
            reason=_brief(attempt, kind, phase_failures),
            agent_id="repeat-failure",
        )
    except (TaskEnqueueError, TaskMintRefusedError) as refusal:
        logger.warning("repeat-failure triage not opened on ticket %s: %s", ticket.pk, refusal)
