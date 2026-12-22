"""A FAIL row stands until what it grades changes; then one independent regrade at the same head is due.

A planning row grades the plan, so a newer plan version is its cause; a row about the MR description grades the
description, so a different description is its cause. Any other row grades the code, which this head cannot change.
The cause in force when the FAIL was first seen is stored per head in ``Ticket.extra``.
"""

import re
from collections.abc import Collection
from datetime import datetime
from hashlib import sha256
from typing import NamedTuple

from teatree.core.models import Rubric, RubricCriterion, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.rubric_planning_rows import planning_row_ordinals

FAIL_CAUSES_KEY = "rubric_fail_causes"
_DESCRIPTION_SUBJECT = re.compile(r"\bdescription\b", re.IGNORECASE)


def description_hash_of(description: str | None) -> str:
    """A short digest of *description*; ``""`` for an unreadable one, which never counts as a change."""
    return "" if description is None else sha256(description.encode()).hexdigest()[:16]


def _latest_plan_pk(ticket: Ticket, *, at_or_before: datetime | None = None) -> int | None:
    plans = PlanArtifact.objects.filter(ticket=ticket)
    if at_or_before is not None:
        plans = plans.filter(recorded_at__lte=at_or_before)
    return plans.order_by("-recorded_at", "-pk").values_list("pk", flat=True).first()


def _failed_rows(rubric: Rubric, head_sha: str) -> list[RubricCriterion]:
    criteria = rubric.criteria_at_head(list(rubric.criteria.all()), head_sha) or []
    return [criterion for criterion in criteria if criterion.status == RubricCriterion.Status.FAIL]


def _stored(rubric: Rubric, head_sha: str) -> dict[str, dict[str, str]]:
    extra = Ticket.objects.get(pk=rubric.ticket.pk).extra or {}
    per_head = (extra.get(FAIL_CAUSES_KEY) or {}).get(head_sha.strip().lower())
    return dict(per_head) if isinstance(per_head, dict) else {}


def _graded_at(row: RubricCriterion) -> str:
    return row.graded_at.isoformat() if row.graded_at else ""


class _RowCause(NamedTuple):
    now: str
    before: str
    graded_at: str
    recorded: bool


def _causes(rubric: Rubric, head_sha: str, *, description_hash: str) -> dict[int, _RowCause]:
    """Each failed row with a cause: the cause now, and the one in force when this very grade was given."""
    planning = planning_row_ordinals(rubric)
    plan_now = _latest_plan_pk(rubric.ticket)
    stored = _stored(rubric, head_sha)
    found: dict[int, _RowCause] = {}
    for row in _failed_rows(rubric, head_sha):
        if row.ordinal in planning:
            now = f"plan:{plan_now}"
            when_graded = _latest_plan_pk(rubric.ticket, at_or_before=row.graded_at) if row.graded_at else plan_now
            derived = f"plan:{when_graded}"
        elif description_hash and _DESCRIPTION_SUBJECT.search(row.text):
            now, derived = f"description:{description_hash}", ""
        else:
            continue
        entry = stored.get(str(row.pk))
        recorded = isinstance(entry, dict) and entry.get("graded_at") == _graded_at(row)
        found[row.pk] = _RowCause(now, entry["cause"] if recorded else derived, _graded_at(row), recorded)
    return found


def changed_causes(rubric: Rubric, head_sha: str, *, description_hash: str = "") -> dict[int, str]:
    """The failed rows whose cause differs from the one in force when they were graded, with the cause now."""
    return {
        pk: cause.now
        for pk, cause in _causes(rubric, head_sha, description_hash=description_hash).items()
        if cause.before and cause.now != cause.before
    }


def regrade_cause(rubric: Rubric, head_sha: str, *, description_hash: str = "") -> str:
    """The changed causes as one stable string for the grading marker; ``""`` when nothing changed."""
    changed = changed_causes(rubric, head_sha, description_hash=description_hash)
    return ",".join(f"{pk}={cause}" for pk, cause in sorted(changed.items()))


def _store(rubric: Rubric, head_sha: str, entries: dict[str, dict[str, str]]) -> None:
    if entries:
        merged = {**_stored(rubric, head_sha), **entries}
        rubric.ticket.merge_extra(merge_into_dicts={FAIL_CAUSES_KEY: {head_sha.strip().lower(): merged}})


def observe_failed_rows(rubric: Rubric, head_sha: str, *, description_hash: str = "") -> None:
    """Record the cause each failed row has now, for the grades that have none recorded yet."""
    _store(
        rubric,
        head_sha,
        {
            str(pk): {"cause": cause.before or cause.now, "graded_at": cause.graded_at}
            for pk, cause in _causes(rubric, head_sha, description_hash=description_hash).items()
            if not cause.recorded
        },
    )


def acknowledge_causes(rubric: Rubric, head_sha: str, *, description_hash: str = "") -> None:
    """Record the changed causes as handled, so the regrade they called for is queued once."""
    causes = _causes(rubric, head_sha, description_hash=description_hash)
    _store(
        rubric,
        head_sha,
        {
            str(pk): {"cause": causes[pk].now, "graded_at": causes[pk].graded_at}
            for pk in changed_causes(rubric, head_sha, description_hash=description_hash)
        },
    )


def grades_the_description(planning_rows: Collection[int], ordinal: int, text: str) -> bool:
    return ordinal not in planning_rows and bool(_DESCRIPTION_SUBJECT.search(text))


def reads_the_description(rubric: Rubric, head_sha: str) -> bool:
    planning_rows = planning_row_ordinals(rubric)
    return any(grades_the_description(planning_rows, row.ordinal, row.text) for row in _failed_rows(rubric, head_sha))


def has_failed_rows(rubric: Rubric, head_sha: str) -> bool:
    return bool(_failed_rows(rubric, head_sha))


def failed_ordinals(rubric: Rubric, head_sha: str) -> frozenset[int]:
    return frozenset(row.ordinal for row in _failed_rows(rubric, head_sha))
