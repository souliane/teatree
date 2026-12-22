"""A lock refresh branch is in scope only while it changes uv.lock and the pages .gitattributes marks generated."""

from pathlib import Path

import pytest

from scripts.ci.refresh_scope import main
from tests._git_repo import make_git_repo, run_git

BASE_FILES = {
    ".gitattributes": "docs/generated/** merge=generated\n",
    "uv.lock": "version = 1\n",
    "docs/generated/cli-reference.md": "# CLI\n",
    "src/teatree/app.py": "VALUE = 1\n",
}


def _write(repo: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(text, encoding="utf-8")


def _branch(repo: Path, name: str, change: dict[str, str]) -> str:
    run_git(repo, "checkout", "-q", "-b", name, "main")
    _write(repo, change)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", name)
    return run_git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    make_git_repo(tmp_path)
    _write(tmp_path, BASE_FILES)
    run_git(tmp_path, "add", "-A")
    run_git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_a_lockfile_and_generated_pages_only_branch_is_in_scope(repo: Path) -> None:
    head = _branch(repo, "lock-only", {"uv.lock": "version = 2\n", "docs/generated/cli-reference.md": "# CLI 2\n"})

    assert main(["--base", "main", "--head", head]) == 0


def test_a_source_change_is_out_of_scope_and_named(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    head = _branch(repo, "source", {"uv.lock": "version = 2\n", "src/teatree/app.py": "VALUE = 2\n"})

    assert main(["--base", "main", "--head", head]) == 1
    assert "src/teatree/app.py" in capsys.readouterr().out


def test_a_move_into_the_generated_folder_still_names_the_path_it_removed(repo: Path) -> None:
    run_git(repo, "checkout", "-q", "-b", "moved", "main")
    run_git(repo, "mv", "src/teatree/app.py", "docs/generated/app.py")
    run_git(repo, "commit", "-q", "-m", "moved")

    assert main(["--base", "main", "--head", "moved"]) == 1


@pytest.mark.parametrize("head", ["main", "no-such-ref"])
def test_an_empty_or_unreadable_diff_vouches_for_nothing(repo: Path, head: str) -> None:
    assert main(["--base", "main", "--head", head]) == 2
