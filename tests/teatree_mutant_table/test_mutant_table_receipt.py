import subprocess
from pathlib import Path

import pytest

from teatree.mutant_table.receipt import JUSTIFICATIONS_FILE, Justifications, MutantTable, ReceiptError, store_path
from teatree.quality.kill_matrix import KillRow


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    return tmp_path


def _table() -> MutantTable:
    rows = (KillRow("t.py::a", ("m1",), (), (), ()), KillRow("t.py::b", (), ("m1",), (), ()))
    return MutantTable("h" * 40, "b" * 40, "mutmut 3", rows, {"t.py::a": "fa", "t.py::b": "fb"}, {"src/x.py": "blob"})


def test_a_written_table_reads_back_equal(repo: Path) -> None:
    table = _table()

    table.write(repo)

    assert MutantTable.read(repo) == table


def test_the_table_lives_in_the_git_admin_dir_not_the_work_tree(repo: Path) -> None:
    _table().write(repo)

    assert store_path(repo, "mutant-table.json").is_relative_to(repo / ".git")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, check=True, capture_output=True, text=True)
    assert status.stdout == ""


def test_no_table_reads_as_none(repo: Path) -> None:
    assert MutantTable.read(repo) is None


def test_a_corrupt_table_fails_loud_instead_of_reading_as_none(repo: Path) -> None:
    path = store_path(repo, "mutant-table.json")
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ReceiptError, match="not valid JSON"):
        MutantTable.read(repo)


def test_a_table_missing_a_field_fails_loud(repo: Path) -> None:
    path = store_path(repo, "mutant-table.json")
    path.parent.mkdir(parents=True)
    path.write_text('{"head": "x"}', encoding="utf-8")

    with pytest.raises(ReceiptError, match="not a mutant table"):
        MutantTable.read(repo)


def test_a_justification_holds_only_while_the_test_body_is_unchanged(repo: Path) -> None:
    Justifications.read(repo).with_entry("t.py::a", "fa", "pins a prose rule").write(repo)

    justifications = Justifications.read(repo)

    assert justifications.valid_for({"t.py::a": "fa"}) == {"t.py::a"}
    assert justifications.valid_for({"t.py::a": "edited"}) == set()
    assert justifications.valid_for({}) == set()
    assert store_path(repo, JUSTIFICATIONS_FILE).is_file()
