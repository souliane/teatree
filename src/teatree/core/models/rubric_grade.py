"""Normalise the grades returned by the verifier and the grading command."""

from teatree.core.models.rubric_delivery import repository_key, valid_dependency
from teatree.core.models.types import RubricGrade


class RubricError(ValueError):
    """A rubric population or grade was rejected at record time — the contract failed."""


def _grade_ordinal(value: object) -> int:
    """*value* as the int the criterion lookup keys on, or a refusal naming the field.

    A JSON ``"0"`` is the shape a hand-written payload most often takes and means
    exactly criterion 0, so it is coerced. Anything that is not a whole number is
    refused rather than silently truncated — a grade aimed at a criterion nobody can
    name is worse than no grade.
    """
    if isinstance(value, bool):
        msg = f"a grade ordinal must be an integer, not a boolean: {value!r}"
        raise RubricError(msg)
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        msg = f"a grade ordinal must be an integer naming a criterion: {value!r}"
        raise RubricError(msg) from exc


def normalize_grades(payload: object) -> list[RubricGrade]:
    if not isinstance(payload, list):
        return []
    grades: list[RubricGrade] = []
    for item in payload:
        if not isinstance(item, dict):
            msg = f"each grade must be an object, not a {type(item).__name__}: {item!r}"
            raise RubricError(msg)
        if item.get("ordinal") is None or item.get("status") is None:
            msg = f"each grade needs an ordinal and a status: {item!r}"
            raise RubricError(msg)
        grade = RubricGrade(
            ordinal=_grade_ordinal(item["ordinal"]),
            status=str(item["status"]),
            rationale=str(item.get("rationale", "")),
        )
        text_hash = str(item.get("text_hash") or "").strip().lower()
        if text_hash:
            grade["text_hash"] = text_hash
        if "dependencies" in item:
            paths = item["dependencies"]
            if not isinstance(paths, list) or not all(valid_dependency(path) for path in paths):
                msg = "Criterion dependencies must be repository-relative paths"
                raise RubricError(msg)
            grade["dependencies"] = sorted(set(paths))
        if repository := item.get("repository"):
            if not isinstance(repository, str) or not repository_key(repository):
                msg = "Criterion repository must identify its forge and project"
                raise RubricError(msg)
            grade["repository"] = repository_key(repository)
        grades.append(grade)
    return grades
