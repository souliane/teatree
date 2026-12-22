"""The LLM-judge verdict a scenario result carries, with a cheaper judge's verdict beside it."""

import dataclasses
from typing import NotRequired, TypedDict


class JudgeJson(TypedDict):
    passed: bool
    skipped: bool
    rationale: str
    alongside: NotRequired["JudgeJson"]


@dataclasses.dataclass(frozen=True)
class JudgeOutcome:
    """The LLM-judge verdict folded into a scenario result."""

    passed: bool
    skipped: bool
    rationale: str
    coverage_incomplete: bool = False
    #: A cheaper judge's verdict on the same run, shown beside this one; it never decides.
    alongside: "JudgeOutcome | None" = None

    @property
    def disagreement(self) -> "JudgeOutcome | None":
        beside = self.alongside
        return beside if beside is not None and not beside.skipped and beside.passed is not self.passed else None

    def as_json(self) -> "JudgeJson":
        verdict = JudgeJson(passed=self.passed, skipped=self.skipped, rationale=self.rationale)
        if self.alongside is not None:
            verdict["alongside"] = self.alongside.as_json()
        return verdict
