"""Replay a reviewer's recorded verdicts against independently labelled repository heads."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.eval.confusion_matrix import build_confusion_matrix
from teatree.eval.corpus_loader import CORPUS_DIR

Verdict = ReviewVerdict.Verdict


class ReviewedHead(BaseModel):
    slug: str
    reviewed_sha: str


class ReviewLabel(ReviewedHead):
    condition: Literal["defect", "clean"]
    evidence: str = Field(min_length=1)


class Decision(ReviewedHead):
    verdict: Verdict


def _read_heads[T: ReviewedHead](path: Path, model: type[T]) -> dict[tuple[str, str], T]:
    heads: dict[tuple[str, str], T] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = model.model_validate_json(line)
        except ValidationError as exc:
            msg = f"{path.name}:{number}: invalid {model.__name__}: {exc.errors(include_input=False)[0]['msg']}"
            raise ValueError(msg) from exc
        slug, head = row.slug.strip().casefold(), row.reviewed_sha.strip().lower()
        if not slug or not is_commit_sha(head):
            msg = f"{path.name}:{number}: a repository and full reviewed_sha are required"
            raise ValueError(msg)
        if (slug, head) in heads:
            msg = f"{path.name}:{number}: duplicate {slug}@{head}"
            raise ValueError(msg)
        heads[slug, head] = row
    return heads


@dataclass(frozen=True)
class ReviewGrade:
    cases: tuple[str, ...]
    summary: str
    passed: bool


def grade_review_decisions(*, labels: Path | None = None, decisions: Path | None = None) -> ReviewGrade:
    truth = _read_heads(labels or CORPUS_DIR / "review-labels.jsonl", ReviewLabel)
    if {case.condition for case in truth.values()} != {"defect", "clean"}:
        msg = "both clean and defective changes need independent labels"
        raise ValueError(msg)
    observed = _read_heads(decisions or CORPUS_DIR / "review-decisions.jsonl", Decision)
    pairs: list[tuple[str, str]] = []
    cases: list[str] = []
    for key, case in truth.items():
        expected = Verdict.HOLD if case.condition == "defect" else Verdict.MERGE_SAFE
        decision = observed.get(key)
        actual = decision.verdict if decision else None
        if actual in {Verdict.HOLD, Verdict.MERGE_SAFE}:
            pairs.append((expected, actual))
        cases.append(f"{key[0]}@{key[1]}  {case.condition}  recorded {actual or 'missing'}")
    matrix = build_confusion_matrix("review_decision", pairs)
    misses = matrix.count(Verdict.HOLD, Verdict.MERGE_SAFE)
    alarms = matrix.count(Verdict.MERGE_SAFE, Verdict.HOLD)
    ungraded = len(truth) - matrix.total
    summary = (
        f"{matrix.total} graded, {misses} {'miss' if misses == 1 else 'misses'}, "
        f"{alarms} false alarm{'s' if alarms != 1 else ''}, {ungraded} ungraded"
    )
    return ReviewGrade(tuple(cases), summary, not (misses or alarms or ungraded))
