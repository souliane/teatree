# test-path: cross-cutting
"""Fitness function: which pictures of a posted evidence note count as a run's screenshots has one home.

``evidence_note_check`` reads the note back and asks the forge whether each embedded picture resolves; the poster
asks the same of what it uploads. A third caller of ``verify_upload``, a second reader of the posted note, or a new
upload-link pattern could count pictures by another rule.
"""

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_TEST_PLAN = "core/management/commands/_test_plan"
_RECORDER = f"{_TEST_PLAN}/evidence_note_check.py"
_POSTER = f"{_TEST_PLAN}/mr_post.py"


def _callers(attribute: str) -> set[str]:
    return {
        path.relative_to(_SRC).as_posix()
        for path in _SRC.rglob("*.py")
        if path.is_relative_to(_SRC / "core")
        and any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute | ast.Name)
            and _named(node.func, attribute)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }


def _named(func: ast.expr, attribute: str) -> bool:
    return (isinstance(func, ast.Attribute) and func.attr == attribute) or (
        isinstance(func, ast.Name) and func.id == attribute
    )


def _upload_pattern_homes() -> set[str]:
    homes: set[str] = set()
    for path in _SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and _named(node.func, "compile") and node.args:
                texts = [part.value for part in ast.walk(node.args[0]) if isinstance(part, ast.Constant)]
                if any(isinstance(text, str) and "/uploads/" in text for text in texts):
                    homes.add(path.relative_to(_SRC).as_posix())
    return homes


def test_which_pictures_of_a_posted_note_count_has_one_home() -> None:
    assert _callers("verify_upload") == {_RECORDER, _POSTER}
    assert _callers("require_posted_evidence") == {"core/management/commands/lifecycle.py"}
    assert _upload_pattern_homes() == {
        "backends/gitlab/uploads.py",
        "core/intake/attachment_manifest.py",
        _RECORDER,
        "core/management/commands/pr.py",
    }
