"""The code review note on a merge request is built in one module, and every poster goes through its one entry."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

HOME = "core/review/self_review_note.py"
ENTRY = "write_review_note"
CALLERS = {HOME, "core/review/verdict_findings_publish.py"}


def _calls(root: Path, name: str) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")) == name
    }


def test_only_the_note_module_builds_a_note() -> None:
    assert _calls(SRC_DIR, "SelfReviewNote") == {HOME}


def test_only_the_note_module_writes_a_note_to_the_forge() -> None:
    assert _calls(SRC_DIR, "post_once") == {HOME}


def test_every_poster_goes_through_the_one_entry() -> None:
    assert _calls(SRC_DIR, ENTRY) == CALLERS


def test_only_the_note_module_writes_through_a_note_target() -> None:
    assert _calls(SRC_DIR, "_write_note") == {HOME}


def test_the_scan_sees_a_second_writer(tmp_path: Path) -> None:
    (tmp_path / "home.py").write_text('where._write_note(None, "text")\n', encoding="utf-8")
    (tmp_path / "second.py").write_text('NoteTarget(host, slug, 1, url)._write_note(None, "text")\n', encoding="utf-8")

    assert _calls(tmp_path, "_write_note") == {"home.py", "second.py"}


def test_the_scan_sees_a_second_poster(tmp_path: Path) -> None:
    (tmp_path / "home.py").write_text("SelfReviewNote(head).post_once(host)\n", encoding="utf-8")
    (tmp_path / "second.py").write_text("note = notes.SelfReviewNote(head)\n", encoding="utf-8")
    (tmp_path / "words.py").write_text('NAME = "SelfReviewNote("\n', encoding="utf-8")

    assert _calls(tmp_path, "SelfReviewNote") == {"home.py", "second.py"}
