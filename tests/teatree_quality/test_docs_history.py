import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.hooks.check_docs_refresh_scope import check_checkout
from teatree.docs_refresh_batch import build_batch
from teatree.quality.docs_history import HistoryUnknownError, StalePage, stale_pages
from teatree.quality.docs_map import load_map


def git_command(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(
        [shutil.which("git") or "/usr/bin/git", *args], cwd=root, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def history_repo(tmp_path: Path) -> Path:
    git_command(tmp_path, "init", "-q", "-b", "main")
    for name, text in {
        "code.py": "value = 1\n",
        "docs/page.md": "# Page\n",
        "docs/docs-map.toml": """[[page]]
path="docs/page.md"
title="Page"
summary="Mechanism"
covers=["code.py"]
generated=[]
reviewed_at="introduced"
""",
    }.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    commit_all(tmp_path, "Introduce reviewed documentation")
    git_command(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return tmp_path


def commit_all(root: Path, message: str) -> None:
    git_command(root, "add", "code.py", "docs")
    git_command(root, "-c", "user.name=Example", "-c", "user.email=example@example.invalid", "commit", "-qm", message)


def test_introduced_resolves_on_main_and_only_source_changes_make_it_stale(history_repo: Path) -> None:
    assert stale_pages(history_repo) == []
    (history_repo / "docs/page.md").write_text("# Page\n\nA typo repair.\n")
    commit_all(history_repo, "Repair prose")
    git_command(history_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert stale_pages(history_repo) == []
    (history_repo / "code.py").write_text("value = 2\n")
    commit_all(history_repo, "Change source")
    git_command(history_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    stale = stale_pages(history_repo)
    assert len(stale) == 1
    assert stale[0].changed_files == ("code.py",)
    assert stale[0].changed_lines == 2


def test_unknown_or_unreviewed_base_stays_stale(history_repo: Path) -> None:
    path = history_repo / "docs/docs-map.toml"
    path.write_text(path.read_text().replace("introduced", "a" * 40))
    assert stale_pages(history_repo)[0].base_sha is None
    path.write_text(path.read_text().replace("a" * 40, "unreviewed"))
    assert stale_pages(history_repo)[0].reason == "unreviewed"


def test_missing_main_history_is_unknown(history_repo: Path) -> None:
    with pytest.raises(HistoryUnknownError):
        stale_pages(history_repo, main_ref="missing-main")


def test_no_map_queues_no_review(tmp_path: Path) -> None:
    assert stale_pages(tmp_path) == []


def test_cumulative_scope_rejects_a_bad_committed_change_with_clean_index(history_repo: Path) -> None:
    base = git_command(history_repo, "rev-parse", "HEAD")
    git_command(history_repo, "remote", "add", "origin", "https://github.com/acme/widget.git")
    page = load_map(history_repo).pages[0]
    batch = build_batch(history_repo, [StalePage(page, (), 0, base, "unreviewed")])
    assert check_checkout(history_repo, batch) == []
    (history_repo / "code.py").write_text("value = 2\n")
    git_command(history_repo, "add", "code.py")
    assert any("code.py" in finding for finding in check_checkout(history_repo, batch))
    commit_all(history_repo, "A change outside selected documentation")
    assert any("code.py" in finding for finding in check_checkout(history_repo, batch))


def test_shallow_history_is_unknown(history_repo: Path, tmp_path: Path) -> None:
    clone = tmp_path / "shallow"
    clone.parent.mkdir(exist_ok=True)
    git_command(history_repo, "clone", "--quiet", "--depth=1", history_repo.as_uri(), str(clone))
    with pytest.raises(HistoryUnknownError, match="shallow"):
        stale_pages(clone)
