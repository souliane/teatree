"""A recent dispatch on a Python/Django repo that ran without a stack skill its repo calls for.

The stack skills (``ac-django`` / ``ac-python`` / ``fastapi``) reach a headless agent only
when the dispatch detected them, and a detection that silently finds nothing leaves no
other trace. This reads what recent attempts RECORDED, the bundle (``TaskAttempt.skills_loaded``)
and the skill receipt (``result["skill_assurance"]``), against what each ticket's dispatch
root AND its own repo clone call for. A wrong detection root, a bundle that lacks a stack
skill, and a finished run that never loaded one its prompt told it to load all show on the
health chip.
"""

from dataclasses import dataclass
from datetime import timedelta

from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.models import Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.worktree.clone_paths import OwnRepoCheckout, dispatch_detection_root
from teatree.skill_support.loading import SkillLoadingPolicy

WINDOW_HOURS = 6
WINDOW = timedelta(hours=WINDOW_HOURS)
MAX_ATTEMPTS = 200
_NAMED_TASKS = 5

type _TaskSkills = list[tuple[int, frozenset[str]]]


@dataclass(frozen=True, slots=True)
class StackSkillGap:
    task_id: int
    missing: frozenset[str] = frozenset()
    never_loaded: frozenset[str] = frozenset()


def stack_skill_gaps() -> list[StackSkillGap]:
    """Newest first: each recent attempt that lacked, or never loaded, a stack skill its repo calls for."""
    expected: dict[int, frozenset[str]] = {}
    gaps: list[StackSkillGap] = []
    attempts = (
        TaskAttempt.objects.filter(started_at__gte=timezone.now() - WINDOW)
        .select_related("task__ticket")
        .order_by("-started_at", "-pk")[:MAX_ATTEMPTS]
    )
    for attempt in attempts:
        named = frozenset(attempt.skills_loaded) | _receipt_names(attempt, "requested")
        if not named:
            continue
        ticket = attempt.task.ticket
        if ticket.pk not in expected:
            expected[ticket.pk] = _stack_skills_for(ticket)
        missing = expected[ticket.pk] - named
        never_loaded = _never_loaded(attempt, expected[ticket.pk])
        if missing or never_loaded:
            gaps.append(StackSkillGap(task_id=attempt.task.pk, missing=missing, never_loaded=never_loaded))
    return gaps


def _stack_skills_for(ticket: Ticket) -> frozenset[str]:
    roots = {root for root in (dispatch_detection_root(ticket), OwnRepoCheckout(ticket).clone()) if root is not None}
    return frozenset(
        name for root in roots for name in SkillLoadingPolicy.detect_framework_skills(root, search_parents=False)
    )


def _receipt_names(attempt: TaskAttempt, key: str) -> frozenset[str]:
    receipt = attempt.result.get("skill_assurance") if isinstance(attempt.result, dict) else None
    names = receipt.get(key) if isinstance(receipt, dict) else None
    return frozenset(name for name in names if isinstance(name, str)) if isinstance(names, list) else frozenset()


def _never_loaded(attempt: TaskAttempt, expected: frozenset[str]) -> frozenset[str]:
    """Only a finished successful run is judged: an in-flight or crashed one may not have reached its loads."""
    if attempt.outcome != TaskAttempt.Outcome.SUCCESS:
        return frozenset()
    told = expected & _receipt_names(attempt, "explicit_load")
    return told - _receipt_names(attempt, "injected") - _receipt_names(attempt, "observed_loads")


def stack_skill_coverage_signals() -> SignalCollection:
    """One WARNING while a recent dispatch on a Python/Django repo lacked or never loaded a stack skill.

    A raising read is named unread by ``collect_signals``, the one fail-open wrapper.
    """
    gaps = stack_skill_gaps()
    missing: _TaskSkills = [(gap.task_id, gap.missing) for gap in gaps if gap.missing]
    never_loaded: _TaskSkills = [(gap.task_id, gap.never_loaded) for gap in gaps if gap.never_loaded]
    parts = [
        f"{len(missing)} dispatch(es) in the last {WINDOW_HOURS} h ran without stack skill(s) "
        f"{_skills(missing)} their repo calls for — newest tasks {_tasks(missing)}"
        if missing
        else "",
        f"{len(never_loaded)} finished run(s) in the last {WINDOW_HOURS} h never loaded {_skills(never_loaded)} "
        f"their prompt told them to load — newest tasks {_tasks(never_loaded)}"
        if never_loaded
        else "",
    ]
    if not any(parts):
        return SignalCollection()
    return SignalCollection(
        (
            HealthSignal(
                fingerprint="stack-skills-missing",
                severity=KnownIssue.Severity.WARNING,
                kind="stack_skills_missing",
                summary="; ".join(part for part in parts if part),
            ),
        )
    )


def _skills(found: _TaskSkills) -> str:
    return ", ".join(sorted({name for _, names in found for name in names}))


def _tasks(found: _TaskSkills) -> str:
    return ", ".join(str(task_id) for task_id, _ in found[:_NAMED_TASKS])
