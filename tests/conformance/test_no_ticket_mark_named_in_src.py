"""The session word appears in no file name or text of the source, tests, docs, skills or agents; ``copilot`` differs.

Source covers model fields, stored keys and migration names; a path counts as much as a line.
"""

import re
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT

_NAMED = re.compile(r"(?<![a-z])pilot", re.IGNORECASE)
_SOURCE_SUFFIXES = frozenset({".py", ".toml", ".txt", ".md", ".html", ".sh", ".json", ".yaml", ".yml"})
#: This guard plants the word it refuses.
_THIS_GUARD = Path(__file__).resolve()

#: Every tree whose files or names a reader, a model or the code takes the behaviour from.
SCANNED = ("src", "tests", "docs", "skills", "agents", "hooks", "evals", "AGENTS.md")


def _files_naming_the_word(root: Path, *, under: tuple[str, ...] = ("",)) -> set[str]:
    paths = {
        path for place in under for path in ((root / place).rglob("*") if (root / place).is_dir() else [root / place])
    }
    return {
        relative
        for path in paths
        if path.is_file() and path.resolve() != _THIS_GUARD and "__pycache__" not in path.parts
        if (relative := path.relative_to(root).as_posix())
        and (
            _NAMED.search(relative)
            or (path.suffix in _SOURCE_SUFFIXES and _NAMED.search(path.read_text(encoding="utf-8", errors="replace")))
        )
    }


def test_no_file_name_or_text_names_the_word() -> None:
    assert _files_naming_the_word(REPO_ROOT, under=SCANNED) == set()


def test_a_new_file_naming_it_is_seen_in_any_spelling(tmp_path: Path) -> None:
    (tmp_path / "board.py").write_text('BOARD = "Pilot board"\n')
    (tmp_path / "hooks.py").write_text('TOOLS = ("copilot",)\n')
    (tmp_path / "blocker.py").write_text('KEY = "pilot_blocker"\n')
    (tmp_path / "models.py").write_text("class Ticket:\n    pilot_mark = BooleanField()\n")

    assert _files_naming_the_word(tmp_path) == {"board.py", "blocker.py", "models.py"}


def test_a_file_whose_name_carries_it_is_seen_whatever_it_holds(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_admission_pilot_before_billingapi.py").write_text("assert True\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "gates.md").write_text("| Admin start approval | the pilot path |\n")

    assert _files_naming_the_word(tmp_path, under=("tests", "docs")) == {
        "tests/test_admission_pilot_before_billingapi.py",
        "docs/gates.md",
    }
