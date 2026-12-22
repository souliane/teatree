"""The AI reading of an ambiguous work disposition: what of this branch is not on the target, and does it matter?

One clean-room turn through :func:`teatree.agents.judge.judge`, so it runs on
whatever harness the instance runs and never needs a session.
It is advisory: the answer is attached as ``investigation`` and never changes
``safe_to_remove``, which only a deterministic proof sets. Answers are cached on disk
per (branch tip, target tip), so a sweep asks once per state of the work.
"""

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path

from teatree.agents.decision import UNCLEAR, Kind, Writer
from teatree.agents.decision_context import Closed, text_view, written_by
from teatree.agents.judge import Ask, Question, judge
from teatree.agents.one_shot import OneShotSpec
from teatree.core.work_disposition.evidence import WorkEvidence
from teatree.core.work_disposition.verdict import Investigation, Verdict, WorkDisposition
from teatree.paths import data_dir_root
from teatree.utils import git
from teatree.utils.git_remote_ops import origin_web_url

ANSWER_VERDICTS = frozenset(
    {
        Verdict.LANDED,
        Verdict.SUPERSEDED,
        Verdict.UNPUSHED_RELEVANT,
        Verdict.UNPUSHED_STALE,
        Verdict.PUSHED_NO_MR,
        Verdict.UNKNOWN,
    }
)
_DIFF_LIMIT = 12000
_LOG_LIMIT = 40
_TIMEOUT_SECONDS = 120.0

SYSTEM_PROMPT = """You decide whether the work on one git branch is already on the target branch, and whether
anything would be lost if the branch were deleted. You get the deterministic evidence and the part of
the diff that is NOT identical on the target. Rules:
- LANDED only if every change in the diff is present on the target in substance (same behaviour), for
  example it arrived through a squash, a grouping merge request, a rebase or a later rewrite.
- SUPERSEDED if the target later replaced this work on purpose (the same code rewritten differently).
- UNPUSHED-RELEVANT or PUSHED-NO-MR if any change carries behaviour, tests or docs the target lacks.
- UNPUSHED-STALE if the missing part is obsolete (it targets code the target removed).
- UNKNOWN if the evidence is not enough. When in doubt, never say LANDED.
Reply with ONE JSON object and nothing else:
{"verdict": "...", "confidence": "high|medium|low", "evidence": ["short facts"],
 "not_in_main": ["path: what is missing"]}"""


_RELEVANT = "UNPUSHED-RELEVANT or PUSHED-NO-MR if any change carries behaviour, tests or docs the target lacks."
_READINGS = {
    Verdict.LANDED.value: (
        "LANDED only if every change in the diff is present on the target in substance (same behaviour)"
    ),
    Verdict.SUPERSEDED.value: (
        "SUPERSEDED if the target later replaced this work on purpose (the same code rewritten differently)."
    ),
    Verdict.UNPUSHED_RELEVANT.value: _RELEVANT,
    Verdict.PUSHED_NO_MR.value: _RELEVANT,
    Verdict.UNPUSHED_STALE.value: (
        "UNPUSHED-STALE if the missing part is obsolete (it targets code the target removed)."
    ),
}


def disposition_question(prompt: str, *, writer: Writer) -> Question[Investigation]:
    closed = Closed(
        "Which reading of the branch do the evidence and the diff support? When in doubt, never say LANDED.",
        _READINGS,
        decided=lambda verdict: (
            None
            if verdict == Verdict.LANDED
            else Investigation(verdict=verdict, confidence="medium", evidence=("read by the decision model",))
        ),
        label=lambda read: read.verdict if read.verdict in _READINGS and not read.harness_error else UNCLEAR,
    )
    spec = OneShotSpec(system_prompt=SYSTEM_PROMPT, tier="balanced", timeout_seconds=_TIMEOUT_SECONDS)
    return Question(
        kind=Kind.WORK_DISPOSITION,
        prompt=prompt,
        spec=spec,
        read=parse_answer,
        best_effort=True,
        model=text_view(closed, lead="One branch's evidence, commits and diff:", text=prompt, writer=writer),
    )


class InvestigationCache:
    """One JSON file per (branch tip, target tip): the same state of the work is never asked twice."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or data_dir_root() / "work-disposition" / "investigations"

    def _path(self, evidence: WorkEvidence) -> Path:
        key = hashlib.sha256(f"{evidence.tip}:{evidence.target_tip}".encode()).hexdigest()[:32]
        return self.root / f"{key}.json"

    def get(self, evidence: WorkEvidence) -> Investigation | None:
        try:
            data = json.loads(self._path(evidence).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return Investigation(
            verdict=str(data.get("verdict", "")),
            confidence=str(data.get("confidence", "")),
            evidence=tuple(str(item) for item in data.get("evidence", [])),
            not_in_main=tuple(str(item) for item in data.get("not_in_main", [])),
        )

    def put(self, evidence: WorkEvidence, investigation: Investigation) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._path(evidence).write_text(json.dumps(asdict(investigation)), encoding="utf-8")


class Investigator:
    """Builds the bounded prompt, asks once, parses the answer; a failed turn yields an UNKNOWN reading."""

    def __init__(self, ask: Ask | None = None, cache: InvestigationCache | None = None) -> None:
        self.ask = ask
        self.cache = cache or InvestigationCache()

    def investigate(self, disposition: WorkDisposition) -> WorkDisposition:
        """*disposition* with an ``investigation`` attached when it needs one; verdict and safety never change."""
        evidence = disposition.evidence
        if not disposition.needs_investigation or not evidence.tip:
            return disposition
        cached = self.cache.get(evidence)
        if cached is not None:
            return replace(disposition, investigation=cached)
        writer = written_by(repositories=[origin_web_url(evidence.repo)])
        question = disposition_question(self.prompt(disposition), writer=writer)
        investigation = judge(question, ask=self.ask).value
        if not investigation.harness_error:
            self.cache.put(evidence, investigation)
        return replace(disposition, investigation=investigation)

    @staticmethod
    def prompt(disposition: WorkDisposition) -> str:
        evidence = disposition.evidence
        missing = list(evidence.paths_not_on_target) or [
            path for path in evidence.net_paths if path not in set(evidence.paths_present_now)
        ]
        diff = git.run(repo=evidence.repo, args=["diff", f"{evidence.target_tip}...{evidence.tip}", "--", *missing])
        commits = git.run(repo=evidence.repo, args=["log", "--oneline", f"{evidence.target_tip}..{evidence.tip}"])
        later = git.run(
            repo=evidence.repo,
            args=["log", "--oneline", f"{evidence.merge_base}..{evidence.target_tip}", "--", *missing],
        )
        facts = {
            "branch": evidence.branch,
            "target": evidence.target,
            "deterministic_verdict": disposition.verdict.value,
            "reasons": list(disposition.reasons),
            "notes": list(disposition.notes),
            "changed_paths": len(evidence.net_paths),
            "identical_on_target_now": list(evidence.paths_present_now),
            "reached_target_once": list(evidence.paths_landed_once),
            "rewritten_on_target_since_fork": list(evidence.paths_rewritten_on_target),
            "landing_merges_naming_it": list(evidence.landing_mentions),
            "tip_age_days": evidence.tip_age_days,
            "commits_on_no_remote": evidence.commits_on_no_remote,
        }
        return (
            f"EVIDENCE\n{json.dumps(facts, indent=1)}\n\n"
            f"BRANCH COMMITS NOT ON TARGET\n{_bounded(commits, _LOG_LIMIT)}\n\n"
            f"TARGET COMMITS SINCE THE FORK ON THOSE PATHS\n{_bounded(later, _LOG_LIMIT)}\n\n"
            f"DIFF OF THE PATHS NOT IDENTICAL ON TARGET (merge-base to branch tip)\n{diff[:_DIFF_LIMIT]}"
        )


def parse_answer(answer: str | None) -> Investigation:
    """The first JSON object in *answer*; anything unreadable, or an unknown verdict, reads as UNKNOWN."""
    if not answer:
        return Investigation(verdict=Verdict.UNKNOWN.value, confidence="low", harness_error="no answer")
    start, end = answer.find("{"), answer.rfind("}")
    try:
        data = json.loads(answer[start : end + 1]) if start != -1 and end > start else {}
    except ValueError:
        data = {}
    verdict = str(data.get("verdict", "")).strip().upper() if isinstance(data, dict) else ""
    if verdict not in {item.value for item in ANSWER_VERDICTS}:
        return Investigation(verdict=Verdict.UNKNOWN.value, confidence="low", harness_error="unreadable answer")
    return Investigation(
        verdict=verdict,
        confidence=str(data.get("confidence", "low")),
        evidence=tuple(str(item) for item in data.get("evidence", []) if item),
        not_in_main=tuple(str(item) for item in data.get("not_in_main", []) if item),
    )


def _bounded(text: str, lines: int) -> str:
    rows = text.splitlines()
    return "\n".join(rows[:lines]) + (f"\n... {len(rows) - lines} more" if len(rows) > lines else "")


__all__ = ["SYSTEM_PROMPT", "InvestigationCache", "Investigator", "disposition_question", "parse_answer"]
