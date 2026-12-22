"""A recorded review verdict is the one derived from the grades: read once, held once, recorded as derived.

``review_planning_hold.hold_for_failed_rows`` turns a merge_safe answer over a FAIL row into the HOLD that is
recorded, through ``GradingScope.merge_safe_over_fail``; ``result_schema_review.review_verdict_of`` is the one read
of an envelope's verdict key. A consumer that reads the key itself, or records a verdict it did not take from that
read, could record the model's raw merge_safe over a failed criterion.
"""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests.conformance._src_tree import iter_all_parsed_modules, parsed_file, walk_nodes

_SRC = Path(__file__).resolve().parents[2] / "src"
_TEATREE = _SRC / "teatree"
_ACCESSOR = "review_verdict_of"
_DERIVATION = "hold_for_failed_rows"
_RECORDED_MODELS = frozenset({"ReviewVerdict", "ReviewEvidence"})

#: (module, enclosing function) of each "verdict" key read that is not a review verdict envelope.
_OTHER_VERDICTS = {
    ("teatree/agents/result_schema_review.py", _ACCESSOR): "the one read",
    ("teatree/agents/judge.py", "_parsed"): "a judge's verdict",
    ("teatree/agents/work_disposition_investigation.py", "get"): "a disposition investigation",
    ("teatree/agents/work_disposition_investigation.py", "parse_answer"): "a disposition investigation",
    ("teatree/agents/result_payloads.py", "triage_verdict"): "a triage recommendation",
    ("teatree/agents/result_payloads.py", "verdict_carries_payload"): "whether any verdict was named at all",
}

#: (module, verdict expression) of each record call whose verdict comes from no reviewer's grades.
_UNGRADED_RECORDS = {
    ("teatree/core/management/commands/review.py", "verdict"): "record-evidence takes no rubric grades",
    ("teatree/core/review/self_review_note.py", "review.verdict"): "the stored envelope the recorder derived",
}


def _modules(*roots: Path) -> Iterator[tuple[str, ast.Module]]:
    for root in roots:
        pairs = iter_all_parsed_modules(root) if root.is_dir() else [(root, parsed_file(root))]
        for path, tree in pairs:
            yield path.relative_to(_SRC).as_posix(), tree


def _enclosing_functions(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    def walk(node: ast.AST, owner: str) -> Iterator[tuple[str, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else owner
            yield name, child
            yield from walk(child, name)

    yield from walk(tree, "")


def _reads_the_verdict_key(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        return isinstance(node.slice, ast.Constant) and node.slice.value == "verdict"
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "verdict"
    )


def _envelope_modules() -> Iterator[tuple[str, ast.Module]]:
    yield from _modules(_TEATREE / "agents")
    yield from _modules(*sorted((_TEATREE / "core" / "management" / "commands").glob("_review_*.py")))


def _is_constant_verdict(value: ast.expr) -> bool:
    return isinstance(value, ast.Attribute) and ast.unparse(value.value).endswith("Verdict")


def _is_the_accessor(value: ast.expr) -> bool:
    return isinstance(value, ast.Call) and ast.unparse(value.func).split(".")[-1] == _ACCESSOR


def _record_verdicts() -> Iterator[tuple[str, ast.expr]]:
    for module, tree in _modules(_TEATREE):
        for node in walk_nodes(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "record"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in _RECORDED_MODELS
            ):
                yield from ((module, kw.value) for kw in node.keywords if kw.arg == "verdict")


def _callers_of(name: str) -> set[str]:
    return {
        module
        for module, tree in _modules(_TEATREE)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == name
    }


def test_no_review_envelope_consumer_reads_the_verdict_key_itself() -> None:
    stray = sorted(
        f"{module}:{getattr(node, 'lineno', '?')} in {owner or '<module>'}"
        for module, tree in _envelope_modules()
        for owner, node in _enclosing_functions(tree)
        if _reads_the_verdict_key(node) and (module, owner) not in _OTHER_VERDICTS
    )

    assert stray == [], f"read the verdict through result_schema_review.{_ACCESSOR}: {stray}"


def test_every_recorded_verdict_is_a_constant_or_the_derived_read() -> None:
    raw = sorted(
        f"{module}: verdict={ast.unparse(value)}"
        for module, value in _record_verdicts()
        if not (_is_constant_verdict(value) or _is_the_accessor(value))
        and (module, ast.unparse(value)) not in _UNGRADED_RECORDS
    )

    assert raw == [], f"record the verdict read by {_ACCESSOR} from the held envelope: {raw}"


def test_both_producers_of_a_graded_verdict_apply_the_one_derivation() -> None:
    assert {
        "teatree/agents/review_envelope_preparation.py",
        "teatree/core/management/commands/_review_rubric.py",
    } <= _callers_of(_DERIVATION)
    assert "teatree/agents/review_envelope_recorder.py" in _callers_of("prepare_review_envelope")


def test_the_merge_safe_over_fail_ladder_has_one_definition() -> None:
    defined = sorted(
        module
        for module, tree in _modules(_TEATREE)
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name in {"merge_safe_over_fail", _DERIVATION}
    )

    assert defined == ["teatree/agents/review_planning_hold.py", "teatree/core/models/rubric_grading_rules.py"]
