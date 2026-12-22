"""Seeds a merge-critic claim that spent its whole retry budget on one failed task."""

import datetime as dt
from collections.abc import Sequence

from django.utils import timezone

from teatree.agents.envelope_refusal import NO_ENVELOPE_ERROR
from teatree.core.models import CriticDispatch, Task, TaskAttempt, Ticket
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS

HARNESS_CRASH_ERROR = (
    'Traceback (most recent call last):\n  File "read_only_news_facts.py", line 11, in <module>\n'
    "ModuleNotFoundError: No module named 'defusedxml'"
)
NON_HARNESS_ERROR = NO_ENVELOPE_ERROR

_EVERY_ATTEMPT_CRASHED = (HARNESS_CRASH_ERROR,) * MAX_DISPATCH_ATTEMPTS


def fail_task(task: Task, *errors: str) -> None:
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
    for error in errors:
        TaskAttempt.objects.create(task=task, exit_code=1, error=error, ended_at=timezone.now())


def saturate_merge_claim(
    ticket: Ticket,
    head_sha: str,
    *,
    errors: Sequence[str] = _EVERY_ATTEMPT_CRASHED,
    deadline_in: dt.timedelta = dt.timedelta(minutes=-1),
) -> CriticDispatch:
    claim = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=head_sha, contract="grade the merge")
    assert claim is not None
    assert claim.task is not None
    fail_task(claim.task, *errors)
    CriticDispatch.objects.filter(pk=claim.pk).update(
        attempts=MAX_DISPATCH_ATTEMPTS, deadline=timezone.now() + deadline_in
    )
    claim.refresh_from_db()
    return claim
