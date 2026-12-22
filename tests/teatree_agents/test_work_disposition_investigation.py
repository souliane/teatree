"""The AI reading of an ambiguous disposition: asked once per state, parsed strictly, never a removal proof.

Real git under ``tmp_path``; the one-shot turn is a fake asker, because a model call is an external.
"""

from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents.decision import Writer
from teatree.agents.judge import judge
from teatree.agents.one_shot import OneShotSpec
from teatree.agents.work_disposition_investigation import (
    InvestigationCache,
    Investigator,
    disposition_question,
    parse_answer,
)
from teatree.core.work_disposition.evidence import EvidenceCollector, ForgeFacts, LiveFacts
from teatree.core.work_disposition.verdict import Verdict, WorkDisposition, decide
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._git_repo import run_git
from tests._owner_aliases import register_owner_aliases
from tests.teatree_core.work_disposition._repos import Scene


class FakeAsker:
    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.prompts: list[str] = []

    def __call__(self, prompt: str, spec: OneShotSpec) -> str | None:
        assert "ONE JSON object" in spec.system_prompt
        self.prompts.append(prompt)
        return self.answer


def _asked_forge(_repo: str, _branch: str) -> ForgeFacts:
    return ForgeFacts(checked=True)


def _asked_live(_branch: str) -> LiveFacts:
    return LiveFacts(checked=True)


@pytest.fixture
def superseded(tmp_path: Path) -> WorkDisposition:
    scene = Scene(tmp_path / "scene")
    scene.branch("feat/old", {"s.txt": "draft\n"})
    run_git(scene.work, "checkout", "-q", "feat/old")
    scene.write("s.txt", "first version\n")
    scene.commit("second step")
    scene.squash_merge("feat/old")
    scene.on_main({"s.txt": "rewritten later\n"}, "refactor s")
    evidence = EvidenceCollector(scene.repo, "origin/main").collect("feat/old", forge=_asked_forge, live=_asked_live)
    return decide(evidence)


def test_an_ambiguous_case_is_asked_once_and_the_answer_is_cached(superseded: WorkDisposition, tmp_path: Path) -> None:
    asker = FakeAsker('{"verdict": "SUPERSEDED", "confidence": "high", "evidence": ["main rewrote s.txt"]}')
    investigator = Investigator(ask=asker, cache=InvestigationCache(tmp_path / "cache"))

    first = investigator.investigate(superseded)
    second = investigator.investigate(superseded)

    assert len(asker.prompts) == 1
    assert first.investigation is not None
    assert first.investigation.verdict == "SUPERSEDED"
    assert second.investigation == first.investigation
    assert "s.txt" in asker.prompts[0]
    assert "rewritten later" in asker.prompts[0] or "first version" in asker.prompts[0]


def test_an_ai_landed_answer_never_makes_the_branch_safe_to_remove(superseded: WorkDisposition, tmp_path: Path) -> None:
    asker = FakeAsker('{"verdict": "LANDED", "confidence": "high"}')

    result = Investigator(ask=asker, cache=InvestigationCache(tmp_path / "cache")).investigate(superseded)

    assert result.investigation is not None
    assert result.investigation.verdict == "LANDED"
    assert result.verdict is Verdict.SUPERSEDED
    assert result.safe_to_remove is False


def test_a_failed_turn_reads_unknown_and_is_not_cached(superseded: WorkDisposition, tmp_path: Path) -> None:
    cache = InvestigationCache(tmp_path / "cache")
    failing = FakeAsker(None)

    result = Investigator(ask=failing, cache=cache).investigate(superseded)

    assert result.investigation is not None
    assert result.investigation.verdict == "UNKNOWN"
    assert cache.get(superseded.evidence) is None


def test_a_clear_case_is_never_sent_to_the_model(tmp_path: Path) -> None:
    scene = Scene(tmp_path / "scene")
    scene.branch("feat/done", {"a.txt": "a\n"})
    scene.squash_merge("feat/done")
    landed = decide(EvidenceCollector(scene.repo, "origin/main").collect("feat/done"))
    asker = FakeAsker('{"verdict": "UNKNOWN"}')

    result = Investigator(ask=asker, cache=InvestigationCache(tmp_path / "cache")).investigate(landed)

    assert asker.prompts == []
    assert result.investigation is None


@pytest.mark.parametrize(
    ("answer", "verdict"),
    [
        ('noise {"verdict": "unpushed-relevant", "not_in_main": ["a.py: the fix"]} trailing', "UNPUSHED-RELEVANT"),
        ('{"verdict": "DELETE IT"}', "UNKNOWN"),
        ("not json at all", "UNKNOWN"),
        ("", "UNKNOWN"),
    ],
)
def test_answers_are_parsed_strictly(answer: str, verdict: str) -> None:
    assert parse_answer(answer).verdict == verdict


class TestTheDecisionModelIsAskedBeside(TestCase):
    @pytest.fixture(autouse=True)
    def _scene(self, superseded: WorkDisposition, tmp_path: Path) -> None:
        self.disposition = superseded
        self.cache = InvestigationCache(tmp_path / "cache")

    def test_the_language_models_reading_stands_and_a_branchs_diff_never_reaches_the_decision_model(self) -> None:
        asker = FakeAsker('{"verdict": "SUPERSEDED", "confidence": "high", "evidence": ["main rewrote s.txt"]}')

        with DecisionModelStub(choosing("1", {"1": 0.97, "2": 0.03})).serving("yes") as model:
            read = Investigator(ask=asker, cache=self.cache).investigate(self.disposition)

        assert read.investigation is not None
        assert read.investigation.verdict == "SUPERSEDED"
        assert (model.requests, recorded_rows()) == ([], [])

    def test_a_branch_of_a_repository_in_the_owners_namespace_reaches_the_decision_model(self) -> None:
        register_owner_aliases("acme")
        origin = "https://forge.example.invalid/acme/scene.git"
        run_git(Path(self.disposition.evidence.repo), "remote", "set-url", "origin", origin)
        asker = FakeAsker('{"verdict": "SUPERSEDED", "confidence": "high", "evidence": ["main rewrote s.txt"]}')

        with DecisionModelStub(choosing("1", {"1": 0.97, "2": 0.03})).serving("yes") as model:
            Investigator(ask=asker, cache=self.cache).investigate(self.disposition)

        (body,) = model.bodies
        assert body["state"].endswith(asker.prompts[0])

    def test_a_reading_of_the_owners_own_repository_is_recorded_beside_the_language_models(self) -> None:
        asker = FakeAsker('{"verdict": "SUPERSEDED", "confidence": "high", "evidence": ["main rewrote s.txt"]}')
        prompt = Investigator(ask=asker, cache=self.cache).prompt(self.disposition)

        with DecisionModelStub(choosing("1", {"1": 0.97, "2": 0.03})).serving("yes") as model:
            read = judge(disposition_question(prompt, writer=Writer.OWN_REPOSITORY), ask=asker).value

        assert read.verdict == "SUPERSEDED"
        (body,) = model.bodies
        assert list(body["questions"]["decision"]["criteria"]) == [
            "LANDED",
            "SUPERSEDED",
            "UNPUSHED-RELEVANT",
            "PUSHED-NO-MR",
            "UNPUSHED-STALE",
            "unclear",
        ]
        assert body["state"].endswith(asker.prompts[0])
        (row,) = recorded_rows()
        assert (row["kind"], row["llm_choice"], row["model_choice"]) == ("work_disposition", 2, 1)
