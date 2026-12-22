"""The factory's own nits and the pushes onto an open merge request are each decided in one home.

- A nit is posted inline only through ``nit_lane._post_missing``, reached only from ``nit_lane.track_nits``, which
  withholds every nit on the factory's own merge request; ``track_nits`` is reached only from ``nit_publish``, and it
  is the one function of ``nit_lane`` that branches on whether the merge request is the factory's own.
- Whether a nit holds the push is decided only where ``is_code_nit`` is read: the finding standard and
  ``self_review_nits``.
- A stray factory nit thread is resolved only by ``merge_gates/stray_nits``, and no nit module schedules a fix round.
- A fix round on an approved head of the owner's MR is refused only through ``approved_head_push_refusal``.
- A push or a target merge onto the live head of an approved or queue-held own MR is decided only by ``head_push``:
  the push path (``forge_push``) and the merge of the target before a run.
- Whether a fix or rework is already open, its planning task included, is read only through ``has_open_work``.
- The factory's own hold of a head, or no review of it, refuses the review request; no answer waives either.
  The hold is decided in ``core/review/own_review_hold`` and read by the review-ask gate alone, which every ask crosses.
"""

import ast
from pathlib import Path

import pytest

import teatree
from tests.conformance._src_tree import relative_modules, walk_nodes

ROOT = Path(teatree.__file__).parent

CALLERS = {
    "_post_missing": {"core/review/nit_lane.py"},
    "track_nits": {"core/review/nit_publish.py"},
    "resolve_fixed_nit_threads": {"merge_gates/stray_nits.py"},
    "is_code_nit": {"core/models/self_review_nits.py"},
    "approved_head_push_refusal": {"core/review/held_head_round.py"},
    "head_push": {"core/push/onto_approved_head.py", "core/worktree/ticket_branch.py"},
    "colleague_approved": {"core/review/approved_head.py"},
    "approver_when_readable": {"core/review/approved_head.py", "loop/persistence_self_pr_review.py"},
    "onto_approved_head_refusal": {"core/forge_push.py"},
    "has_open_work": {"core/review/held_head_round.py", "loop/default_branch_repair.py", "loop/persistence.py"},
    "own_review_hold_block": {"loop/scanners/review_ask_gate.py"},
    "own_review_hold": {"loop/scanners/review_ask_gate.py"},
}
NIT_MODULES = frozenset({"nit_lane", "nit_publish", "stray_nits"})


def _called(tree: ast.Module) -> set[str]:
    return {
        name
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
        and (name := node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", ""))
    }


def _reads_own_pr(node: ast.AST) -> bool:
    return any(
        (isinstance(sub, ast.Attribute) and sub.attr == "own_pr") or (isinstance(sub, ast.Name) and sub.id == "own_pr")
        for sub in ast.walk(node)
    )


def _branching_on_own_pr(tree: ast.Module) -> set[str]:
    return {
        function.name
        for function in walk_nodes(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if (isinstance(node, ast.If | ast.IfExp | ast.While) and _reads_own_pr(node.test))
        or (isinstance(node, ast.BoolOp) and _reads_own_pr(node))
        or (isinstance(node, ast.comprehension) and any(_reads_own_pr(condition) for condition in node.ifs))
    }


def _sources() -> dict[str, ast.Module]:
    return relative_modules(ROOT)


@pytest.fixture(scope="module")
def sources() -> dict[str, ast.Module]:
    return _sources()


@pytest.mark.parametrize(("name", "homes"), sorted(CALLERS.items()))
def test_each_concept_is_called_only_from_its_home(sources: dict[str, ast.Module], name: str, homes: set[str]) -> None:
    callers = {rel for rel, tree in sources.items() if name in _called(tree)}

    assert callers == homes


def _asks_for_an_open_planning_task(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and (node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", ""))
        in {"has_open_task", "open_task_in_phase"}
        and any(
            keyword.arg == "phase" and isinstance(keyword.value, ast.Constant) and keyword.value.value == "planning"
            for keyword in node.keywords
        )
        for node in ast.walk(tree)
    )


def test_the_planning_task_of_an_open_fix_is_read_in_one_home(sources: dict[str, ast.Module]) -> None:
    readers = {rel for rel, tree in sources.items() if _asks_for_an_open_planning_task(tree)}

    assert readers == {"core/factory/phase_task_mint.py"}


def test_no_nit_module_schedules_a_fix_round(sources: dict[str, ast.Module]) -> None:
    scheduling = sorted(
        rel
        for rel, tree in sources.items()
        if Path(rel).stem in NIT_MODULES and {"schedule_merge_rework", "schedule_implementing"} & _called(tree)
    )

    assert scheduling == []


def test_only_track_nits_branches_on_the_factorys_own_merge_request(sources: dict[str, ast.Module]) -> None:
    assert _branching_on_own_pr(sources["core/review/nit_lane.py"]) == {"track_nits"}


def test_no_module_is_named_for_a_nit_fix_round() -> None:
    assert not list(ROOT.rglob("*nit_fix_round*.py"))


@pytest.mark.parametrize(
    ("planted", "name"),
    [
        (
            "from teatree.core.review.nit_lane import track_nits\ntrack_nits(host=h, pr_url=u, head_sha=s, points=p)",
            "track_nits",
        ),
        ("nit_lane._post_missing(host, pr_url=u, head_sha=s, points=p, own_pr=False)", "_post_missing"),
        ("if finding_standard.is_code_nit(finding): hold()", "is_code_nit"),
    ],
)
def test_the_pin_sees_a_second_caller(planted: str, name: str) -> None:
    assert name in _called(ast.parse(planted))


@pytest.mark.parametrize(
    ("planted", "name"),
    [
        ("def _paired_comments(context, points):\n    return () if context.own_pr else points\n", "_paired_comments"),
        (
            "def _paired_comments(context, points):\n    return [p for p in points if not context.own_pr]\n",
            "_paired_comments",
        ),
        ("def _post_missing(points, own_pr):\n    if own_pr and points:\n        return\n", "_post_missing"),
    ],
)
def test_the_own_pr_pin_sees_a_second_decision(planted: str, name: str) -> None:
    assert _branching_on_own_pr(ast.parse(planted)) == {name}
