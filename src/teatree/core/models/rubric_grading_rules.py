"""The rules a rubric grade is checked against, shared by the recorder, the pre-record check and the briefs."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from teatree.core.models.rubric import RubricCriterion
from teatree.core.models.types import RubricGrade

GRADE_PASSED = RubricCriterion.Status.PASS.value
GRADE_FAILED = RubricCriterion.Status.FAIL.value
GRADED_STATUSES = (GRADE_PASSED, GRADE_FAILED)
GRADE_DEFERRED = "deferred"
#: What a verdict may return for a row; the deferred one is accepted only before the merge request opens.
GRADE_ANSWERS = (*GRADED_STATUSES, GRADE_DEFERRED)

PASSED_GRADE_RATIONALE_RULE = (
    "a PASS needs a rationale citing what proves the criterion — a unit, integration, functional "
    "or e2e test, named in free-form prose. An uncited PASS is the 'declared done on an unrun test' "
    "claim this rubric exists to refuse (a FAIL needs no citation)"
)

MERGE_SAFE_OVER_FAIL_RULE = (
    "one envelope cannot both vouch for the head and record an unmet acceptance criterion, and a FAIL is "
    "never overridable, so the verdict is recorded as `hold`, not as the merge_safe it answered. Return `hold` if "
    "the criteria really are unmet, or re-grade them honestly if they are not"
)

MERGE_SAFE_OVER_FAIL_LADDER = (
    "When every FAIL row grades the plan the HOLD is one that a planning pass answers; otherwise each FAIL row is "
    "a blocking finding of the HOLD. An unmet row, or a gate that came back INCOMPLETE, is a `hold` with a "
    "blocking finding, never FAIL rows under merge_safe"
)

DEFERRED_ROW_RULE = (
    "Before the merge request opens, a row only the open merge request can prove (its e2e run, CI, description or "
    f'existence) is graded "{GRADE_DEFERRED}", never FAIL: none of them exists yet, and the grading review grades '
    "that row at the pull request head"
)

QUOTED_COUNT_RULE = (
    "A count or measure that a row or rationale quotes is computed with the check that enforces it, re-run at "
    "the head you grade, never with an approximating grep"
)


class MergeSafeOverFail(StrEnum):
    """What becomes of a ``merge_safe`` verdict that grades rows FAIL."""

    NOT_APPLICABLE = "not_applicable"
    PLANNING_HOLD = "planning_hold"
    UNMET_HOLD = "unmet_hold"


def grade_status_refusal(status: str, rationale: str) -> str:
    normalized = status.strip().lower()
    if normalized not in GRADED_STATUSES:
        return f"Unknown grade status {status!r}; a grade is one of {sorted(GRADED_STATUSES)} (PENDING is not a grade)"
    if normalized == GRADE_PASSED and not rationale.strip():
        return PASSED_GRADE_RATIONALE_RULE
    return ""


def grade_shape(*, pre_open: bool = False) -> str:
    answers = "|".join(f'"{answer}"' for answer in (GRADE_ANSWERS if pre_open else GRADED_STATUSES))
    return (
        f'{{"ordinal": <int>, "text_hash": "<hash from brief>", "status": {answers}, '
        '"rationale": "<what proves it>", "dependencies": ["<each required repository-relative path>"]}'
    )


def grade_rule_lines() -> tuple[str, ...]:
    return (
        "",
        "RUBRIC: grade here; independent verifier != maker:",
        f'  "rubric_grades": [{grade_shape()}, ...]',
        "Grade every row except CARRIED; grade to override a carry.",
        "An ungraded RE-GRADE row records nothing. A PASS cites a test; a FAIL needs none.",
        "A grade set that breaks one of these rules is not recorded as returned:",
        f"  {PASSED_GRADE_RATIONALE_RULE}.",
        "  Grade using an ordinal and its current text_hash from the list.",
        f"  once the merge request is open, a status other than {' or '.join(GRADED_STATUSES)} is refused too.",
        "  A merge_safe verdict that grades a criterion FAIL is never recorded as merge_safe:",
        f"  {MERGE_SAFE_OVER_FAIL_RULE}.",
        f"  {MERGE_SAFE_OVER_FAIL_LADDER}.",
        f"{DEFERRED_ROW_RULE}.",
        f"{QUOTED_COUNT_RULE}.",
    )


@dataclass(frozen=True, slots=True)
class GradingScope:
    """What a rubric holds, read once, so grades can be checked without a query."""

    rubric_pk: int
    ticket_pk: int
    text_hashes: Mapping[int, str]
    planning_rows: frozenset[int] = frozenset()

    def merge_safe_over_fail(self, failed: Collection[int]) -> MergeSafeOverFail:
        if not failed:
            return MergeSafeOverFail.NOT_APPLICABLE
        return MergeSafeOverFail.PLANNING_HOLD if set(failed) <= self.planning_rows else MergeSafeOverFail.UNMET_HOLD

    def ungraded_ordinals(self, grades: Sequence[RubricGrade]) -> list[int]:
        named = {int(grade["ordinal"]) for grade in grades if grade.get("ordinal") is not None}
        return sorted(ordinal for ordinal in self.text_hashes if ordinal not in named)

    def grade_refusal(self, grade: RubricGrade, *, require_text_hash: bool = True) -> str:
        ordinal = grade["ordinal"]
        stored_hash = self.text_hashes.get(ordinal)
        if stored_hash is None:
            return f"no criterion with ordinal {ordinal!r} on rubric {self.rubric_pk}"
        claimed_hash = str(grade.get("text_hash") or "").strip().lower()
        if require_text_hash and not claimed_hash:
            return f"criterion #{ordinal} requires its current text_hash {stored_hash}"
        if claimed_hash and claimed_hash != stored_hash:
            return f"grade text_hash {claimed_hash} differs from stored criterion text_hash {stored_hash}"
        return grade_status_refusal(str(grade["status"]), str(grade.get("rationale", "")))
