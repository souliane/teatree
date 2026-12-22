"""The code review note's marker is read in one module, and the one bound merge waits on it before any approval."""

import ast
from pathlib import Path

from teatree.core.review.code_review_wording import NOTE_MARKER
from tests.conformance._src_tree import SRC_DIR, python_files

NOTE_HOME = "core/review/self_review_note.py"
MARKER_READERS = {"core/review/code_review_wording.py", NOTE_HOME}
NOTE_GATE = "core/gates/review_note_gate.py"
BOUND_MERGE = "core/merge/execution.py"
WAIT = "assert_review_note_published"
AFTER_THE_WAIT = ("assert_merge_approved", "_attempt_bound_merge")


def _called(node: ast.AST) -> list[str]:
    calls = [
        (call.lineno, call.col_offset, call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id)
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute | ast.Name)
    ]
    return [name for *_, name in sorted(calls)]


def _modules_calling(name: str) -> set[str]:
    return {
        str(path.relative_to(SRC_DIR))
        for path in python_files(SRC_DIR)
        if name in (source := path.read_text(encoding="utf-8")) and name in _called(ast.parse(source))
    }


def _reads_the_marker(source: str) -> bool:
    tree = ast.parse(source)
    imported = any(
        isinstance(node, ast.ImportFrom)
        and (node.module or "").endswith("self_review_note")
        and any(alias.name == "MARKER_PREFIX" for alias in node.names)
        for node in ast.walk(tree)
    )
    spelled = any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and f"{NOTE_MARKER}: sha" in node.value
        for node in ast.walk(tree)
    )
    named = any(isinstance(node, ast.Name) and node.id == "NOTE_MARKER" for node in ast.walk(tree))
    return imported or spelled or named


def _marker_readers(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        if NOTE_MARKER in (source := path.read_text(encoding="utf-8")) or "MARKER" in source
        if _reads_the_marker(source)
    }


def _waits_first(source: str) -> bool:
    merge = next(
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "execute_bound_merge"
    )
    calls = _called(merge)
    return WAIT in calls and all(calls.index(WAIT) < calls.index(later) for later in AFTER_THE_WAIT if later in calls)


def test_only_the_note_home_reads_the_note_marker() -> None:
    assert _marker_readers(SRC_DIR) == MARKER_READERS


def test_the_note_is_judged_for_a_merge_through_one_entry_point() -> None:
    assert _modules_calling("merge_refusal") == {NOTE_GATE}
    assert _modules_calling(WAIT) == {BOUND_MERGE}


def test_the_bound_merge_waits_on_the_note_before_it_asks_for_an_approval_or_merges() -> None:
    assert _waits_first((SRC_DIR / BOUND_MERGE).read_text(encoding="utf-8"))


def test_the_scan_sees_an_approval_or_a_merge_before_the_note() -> None:
    late = "def execute_bound_merge():\n    assert_merge_approved(r, h)\n    assert_review_note_published(q, h)\n"
    never = "def execute_bound_merge():\n    _attempt_bound_merge(q)\n"

    assert not _waits_first(late)
    assert not _waits_first(never)


def test_the_scan_sees_a_marker_read_by_import_or_by_its_spelled_text(tmp_path: Path) -> None:
    (tmp_path / "by_import.py").write_text(
        "from teatree.core.review.self_review_note import MARKER_PREFIX\n", encoding="utf-8"
    )
    (tmp_path / "spelled.py").write_text(
        f'def passed(body, head):\n    return f"{NOTE_MARKER}: sha={{head}} verdict=merge_safe" in body\n',
        encoding="utf-8",
    )
    (tmp_path / "unrelated.py").write_text('MARKER_PREFIX = "<!-- other:"\n', encoding="utf-8")

    assert _marker_readers(tmp_path) == {"by_import.py", "spelled.py"}
