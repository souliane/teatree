"""The docs-reading lister names every test file a change to a document can turn red, and never an empty list."""

from pathlib import Path

import pytest

from scripts.ci.docs_reading_tests import READS_NO_DOCUMENT, docs_reading_tests, main


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    _write(tmp_path, "tests/test_walks.py", "from pathlib import Path\nALL = sorted(Path('docs').rglob('*.md'))\n")
    _write(tmp_path, "tests/test_names_one.py", "def test_x():\n    assert open('docs/one.md')\n")
    _write(tmp_path, "tests/_corpus.py", "import os\nDOCS_DIR = 'docs'\nFILES = os.listdir(DOCS_DIR)\n")
    _write(tmp_path, "tests/test_through_a_helper.py", "from tests._corpus import FILES\n")
    _write(tmp_path, "src/teatree/quality/docs_scanner.py", "import os\nFILES = list(os.walk('docs'))\n")
    _write(tmp_path, "tests/test_through_a_reader.py", "from teatree.quality import docs_scanner\n")
    _write(tmp_path, "tests/test_unrelated.py", "def test_y():\n    assert 1\n")
    _write(tmp_path, "scripts/test_overlay_walk.py", "import os\nFILES = os.listdir('docs')\n")
    return tmp_path


def test_a_test_that_walks_a_docs_folder_is_listed(tree: Path) -> None:
    assert "tests/test_walks.py" in docs_reading_tests("tests", root=tree)


def test_a_test_that_names_one_document_is_left_to_the_shards(tree: Path) -> None:
    assert "tests/test_names_one.py" not in docs_reading_tests("tests", root=tree)


def test_a_test_that_names_a_helper_or_a_reader_that_walks_the_folder_is_listed(tree: Path) -> None:
    listed = docs_reading_tests("tests", root=tree)

    assert {"tests/test_through_a_helper.py", "tests/test_through_a_reader.py"} <= set(listed)


def test_a_helper_is_never_listed_and_an_unrelated_test_is_not(tree: Path) -> None:
    listed = docs_reading_tests("tests", root=tree)

    assert "tests/_corpus.py" not in listed
    assert "tests/test_unrelated.py" not in listed


def test_each_suite_lists_only_its_own_files(tree: Path) -> None:
    assert docs_reading_tests("scripts", root=tree) == ["scripts/test_overlay_walk.py"]
    assert not [path for path in docs_reading_tests("tests", root=tree) if path.startswith("scripts/")]


def test_it_prints_the_files_and_exits_zero(
    tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.chdir(tree)

    assert main(["tests"]) == 0
    assert "tests/test_walks.py" in capsys.readouterr().out.split()


def test_it_refuses_an_empty_list_because_pytest_would_then_run_the_whole_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _write(tmp_path, "tests/test_unrelated.py", "def test_y():\n    assert 1\n")
    monkeypatch.chdir(tmp_path)

    assert main(["tests"]) == 1
    assert capsys.readouterr().out == ""


def test_a_file_that_only_walks_the_tests_tree_is_left_out_of_the_real_tree_s_list() -> None:
    root = Path(__file__).resolve().parents[1]
    listed = docs_reading_tests("tests", root=root)

    assert listed
    for path in READS_NO_DOCUMENT:
        assert (root / path).is_file()
        assert path not in listed
