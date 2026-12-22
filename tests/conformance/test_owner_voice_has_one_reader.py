"""Only the owner-voice module reads the voice file setting; the phase blocks and the dispatch refusal ask it."""

import ast
from pathlib import Path

import teatree
from tests.conformance._src_tree import python_files

_SOURCE = Path(teatree.__file__).parent
_SETTING = "owner_voice_file"


def readers(root: Path) -> set[str]:
    """Every module under *root* that reads the setting as an attribute or names it in a string."""
    found: set[str] = set()
    for path in python_files(root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Attribute) and node.attr == _SETTING) or (
                isinstance(node, ast.Constant) and node.value == _SETTING
            ):
                found.add(path.relative_to(root).as_posix())
    return found


def callers(root: Path, name: str) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }


def test_the_owner_voice_module_alone_reads_the_voice_file_setting() -> None:
    assert readers(_SOURCE) == {"core/publishing/owner_voice.py"}


def test_every_brief_and_the_dispatch_refusal_ask_the_one_resolver() -> None:
    assert callers(_SOURCE, "owner_voice_lines") == {"agents/phase_blocks.py", "core/publishing/owner_voice.py"}
    assert callers(_SOURCE, "owner_voice_refusal") == {"agents/dispatch_refusal.py"}


def test_a_second_reader_planted_elsewhere_is_found(tmp_path: Path) -> None:
    (tmp_path / "attribute.py").write_text(f"def voice(settings):\n    return settings.{_SETTING}\n", encoding="utf-8")
    (tmp_path / "keyed.py").write_text(f"KEY = {_SETTING!r}\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("def voice(settings):\n    return settings.owner_name\n", encoding="utf-8")

    assert readers(tmp_path) == {"attribute.py", "keyed.py"}
