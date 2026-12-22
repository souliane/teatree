"""The paid evaluation of the decision model reads its committed cases through the builders the sites use."""

import ast
import json
from pathlib import Path

from django.test import TestCase

from teatree.agents.decision import KINDS, UNCLEAR, Kind
from teatree.ops.management.commands.decision_model import QUESTIONS, VIEWS, Origin
from teatree.ops.models import Operator
from tests._owner_aliases import register_owner_aliases

_ROOT = Path(__file__).resolve().parents[2]
_CASES = _ROOT / "evals" / "decision_model"
_WORDING_HOME = "src/teatree/agents/rule_questions.py"
_BUILDING_NO_VIEW = (
    "src/teatree/agents/core_rule_sites.py",
    "src/teatree/agents/agent_verdict_sites.py",
    "src/teatree/ops/management/commands/decision_model.py",
)
_VIEW_MAKERS = frozenset({"text_view", "labelled", "Closed", "ModelView"})
_SHORTEST_WORDING = 20
_REPOSITORY = "https://gitlab.com/owner/tools"
_SENDER = "U0OWNER"


def _cases() -> list[tuple[str, dict]]:
    return [
        (f"{path.name}:{number}", json.loads(line))
        for path in sorted(_CASES.glob("*.jsonl"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if line.strip()
    ]


def _tree(path: str) -> ast.Module:
    return ast.parse((_ROOT / path).read_text(encoding="utf-8"))


def _called(tree: ast.Module) -> set[str]:
    return {
        node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name | ast.Attribute)
    }


def _wording(tree: ast.Module) -> set[str]:
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) >= _SHORTEST_WORDING
    }


def test_every_kind_the_model_is_asked_has_one_builder_and_committed_cases() -> None:
    asked = {kind for kind, policy in KINDS.items() if policy.asked}

    assert set(QUESTIONS) | set(VIEWS) == asked
    assert set(QUESTIONS) & set(VIEWS) == set()
    assert {Kind(case["kind"]) for _where, case in _cases()} == asked


def test_a_case_carries_its_input_and_gold_answer_and_never_a_wording_or_an_identity() -> None:
    carried = {key for _where, case in _cases() for key in case}

    assert carried & {"instructions", "criteria", "choices", "lead", "state", "repositories", "sender"} == set()
    assert all("gold" in case for _where, case in _cases())


def test_the_sites_and_the_evaluation_build_no_view_and_copy_no_wording_of_their_own() -> None:
    wording = _wording(_tree(_WORDING_HOME))

    for path in _BUILDING_NO_VIEW:
        tree = _tree(path)
        assert (path, _called(tree) & _VIEW_MAKERS) == (path, set())
        assert (path, _wording(tree) & wording) == (path, set())


class TestEveryCommittedCaseBuildsThroughTheProductionBuilders(TestCase):
    def test_each_case_leaves_for_the_model_and_its_gold_answer_is_one_of_the_choices(self) -> None:
        register_owner_aliases("owner")
        Operator.objects.create(gitlab_handle="owner", role="admin", slack_id=_SENDER)

        origin = Origin(_REPOSITORY, _SENDER)

        for where, case in _cases():
            view = origin.view(case)
            gold = case["gold"] if isinstance(case["gold"], list) else [case["gold"]]
            with self.subTest(case=where):
                assert view.leaves
                assert not view.shows_credential
                assert view.state.split("\n", 1)[1].strip()
                assert set(gold) <= {*view.criteria, UNCLEAR}
