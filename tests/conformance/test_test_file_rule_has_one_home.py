"""Which file holds tests is decided in ``teatree.quality.test_path_mirror.is_test_file`` only."""

import ast
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, python_files

HOME = "src/teatree/quality/test_path_mirror.py"
#: CI runs it with the runner's python before the project is installed, so it cannot import the home.
STANDALONE = "scripts/ci/docs_reading_tests.py"
SCANNED = ("scripts", "src/teatree/quality")


def spellers(root: Path, folders: tuple[str, ...]) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for folder in folders
        for path in python_files(root / folder)
        if any(
            isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith("_test.py")
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }


def test_only_the_home_spells_the_test_file_suffix() -> None:
    assert spellers(REPO_ROOT, SCANNED) == {HOME, STANDALONE}


def test_a_second_spelling_is_found(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "deal.py").write_text('PATTERNS = ("test_*.py", "*_test.py")\n', encoding="utf-8")

    assert spellers(tmp_path, ("scripts",)) == {"scripts/deal.py"}
