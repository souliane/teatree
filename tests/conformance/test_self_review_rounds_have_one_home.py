"""The rules that stop self-review rounds adding nothing each have one home.

A finding is judged once per ticket (``SelfReview.settled_by``), a finding only an open MR can satisfy
never holds a self-review (``finding_standard.cites_the_unopened_merge_request``), and the gates the
memory floor does not stop are one tuple (``verify_gates.CHEAP_GATE_HOOKS``), and a scanner incident
is keyed by its cause in one detector (``LoopHealthDetector.cause_key``).
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

_SETTLED_HOME = "core/models/self_review.py"
_ANSWER_STANDS_REGISTRY = "core/model_registries.py"
_FINDING_HOME = "core/models/finding_standard.py"
_CHEAP_GATES_HOME = "cli/verify_gates.py"
_INCIDENT_KEY_HOME = "loop/self_improve/detectors/loop_health.py"
_HELD_REVIEW_HOME = "core/factory/held_review_card.py"
_HELD_REVIEW_MARKER_HOME = "core/models/question_subject.py"


def _modules(root: Path) -> list[tuple[str, ast.Module]]:
    return [(str(path.relative_to(root)), tree) for path, tree in parsed_modules(root)]


def _strings(tree: ast.AST) -> list[str]:
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _resolver_readers(root: Path, name: str) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", "")) == "get_resolver"
        and any(isinstance(arg, ast.Constant) and arg.value == name for arg in node.args)
    }


def _names_a_rubric_row_and_the_merge_request(text: str) -> bool:
    folded = text.casefold()
    return "rubric" in folded and any(word in folded for word in ("merge request", "mr", "pull request"))


def _rubric_patterns(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", "") == "compile"
        and _names_a_rubric_row_and_the_merge_request(" ".join(text for arg in node.args for text in _strings(arg)))
    } | {path for path, tree in _modules(root) if any(text.startswith(r"\s*(?:rubric") for text in _strings(tree))}


def _cheap_gate_tuples(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Tuple) and {"tach", "import-linter"} <= set(_strings(node))
    }


def _incident_key_builders(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        if any(text.startswith(("scanner::", "cause::")) for text in _strings(tree))
    }


def _held_review_bound_readers(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "hold_card_after"
    }


def _held_review_marker_homes(root: Path) -> set[str]:
    return {path for path, tree in _modules(root) if any(text.startswith("held-review:") for text in _strings(tree))}


def test_only_the_held_review_card_reads_how_long_a_hold_may_wait() -> None:
    assert _held_review_bound_readers(SRC_DIR) == {_HELD_REVIEW_HOME}
    assert _held_review_marker_homes(SRC_DIR) == {_HELD_REVIEW_MARKER_HOME}
    calls = [
        node
        for node in ast.walk(dict(_modules(SRC_DIR))[_HELD_REVIEW_HOME])
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "stuck_idle_hours"
    ]
    assert len(calls) == 1


def test_only_the_loop_health_detector_builds_a_scanner_incident_key() -> None:
    assert _incident_key_builders(SRC_DIR) == {_INCIDENT_KEY_HOME}


def test_only_the_self_review_reads_whether_an_earlier_judgement_stands() -> None:
    assert _resolver_readers(SRC_DIR, "self_review_answer_stands") == {_SETTLED_HOME}
    assert "self_review_answer_stands" in _strings(dict(_modules(SRC_DIR))[_ANSWER_STANDS_REGISTRY])


def test_only_the_finding_standard_recognises_a_finding_that_needs_the_merge_request() -> None:
    assert _rubric_patterns(SRC_DIR) == {_FINDING_HOME}


def test_the_cheap_gates_are_declared_once() -> None:
    assert _cheap_gate_tuples(SRC_DIR) == {_CHEAP_GATES_HOME}


def test_each_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "import re\n"
        "stands = get_resolver('self_review_answer_stands')\n"
        "NO_MR = re.compile(r'rubric #7: the MR body')\n"
        "GATES = ('tach', 'import-linter')\n"
        "KEY = f'cause::{digest}'\n"
        "AFTER = hold_card_after()\n"
        "MARKER = 'held-review:7'\n",
        encoding="utf-8",
    )

    assert _resolver_readers(tmp_path, "self_review_answer_stands") == {"second.py"}
    assert _rubric_patterns(tmp_path) == {"second.py"}
    assert _cheap_gate_tuples(tmp_path) == {"second.py"}
    assert _incident_key_builders(tmp_path) == {"second.py"}
    assert _held_review_bound_readers(tmp_path) == {"second.py"}
    assert _held_review_marker_homes(tmp_path) == {"second.py"}
