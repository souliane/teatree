import logging
from pathlib import Path

import pytest

from teatree.core.modelkit import checkout_tree
from tests._git_repo import make_git_repo, run_git

LOCAL_SETTINGS = [
    ".claude/settings.local.json",
    "tools/config.local.json",
    ".env",
    ".env.production",
    "service.env",
    ".envrc",
    ".vscode/settings.json",
    ".idea/workspace.xml",
]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout with a tracked change, a new file of the run's, an ignored file and every kind of local setting."""
    checkout = make_git_repo(tmp_path / "checkout")
    (checkout / ".gitignore").write_text("build.log\n", encoding="utf-8")
    (checkout / "tracked.txt").write_text("before\n", encoding="utf-8")
    run_git(checkout, "add", ".gitignore", "tracked.txt")
    run_git(checkout, "commit", "-q", "-m", "base")
    (checkout / "tracked.txt").write_text("after\n", encoding="utf-8")
    (checkout / "src").mkdir()
    (checkout / "src" / "new.py").write_text("print('new')\n", encoding="utf-8")
    (checkout / "build.log").write_text("ignored\n", encoding="utf-8")
    for local in LOCAL_SETTINGS:
        (checkout / local).parent.mkdir(parents=True, exist_ok=True)
        (checkout / local).write_text("machine-only-value\n", encoding="utf-8")
    return checkout


def _paths(repo: Path, tree: str) -> set[str]:
    return set(run_git(repo, "ls-tree", "-r", "--name-only", tree).splitlines())


def test_the_tree_holds_the_tracked_change_and_the_runs_new_file(repo: Path) -> None:
    tree = checkout_tree.working_tree(repo, run_git(repo, "rev-parse", "HEAD"))

    assert _paths(repo, tree) == {".gitignore", "tracked.txt", "src/new.py"}
    assert run_git(repo, "show", f"{tree}:tracked.txt") == "after"
    assert run_git(repo, "status", "--porcelain", "--", "tracked.txt") == "M tracked.txt"


@pytest.mark.parametrize("left_out", [*LOCAL_SETTINGS, "build.log"])
def test_a_local_setting_or_an_ignored_file_never_enters_the_tree(repo: Path, left_out: str) -> None:
    assert left_out not in _paths(repo, checkout_tree.working_tree(repo, run_git(repo, "rev-parse", "HEAD")))


def test_the_local_settings_left_out_are_named_and_their_content_is_not(
    repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=checkout_tree.__name__):
        checkout_tree.working_tree(repo, run_git(repo, "rev-parse", "HEAD"))

    assert all(local in caplog.text for local in LOCAL_SETTINGS)
    assert "machine-only-value" not in caplog.text
    assert "build.log" not in caplog.text


def test_a_tracked_local_setting_keeps_its_change(repo: Path) -> None:
    run_git(repo, "add", "-f", ".envrc")
    run_git(repo, "commit", "-q", "-m", "tracked on purpose")
    (repo / ".envrc").write_text("changed\n", encoding="utf-8")

    tree = checkout_tree.working_tree(repo, run_git(repo, "rev-parse", "HEAD"))

    assert run_git(repo, "show", f"{tree}:.envrc") == "changed"


def test_untracked_files_that_cannot_be_listed_are_all_left_out(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = checkout_tree._listed

    def unlistable(path: Path, args: list[str], env: dict[str, str], stdin: str = "") -> str | None:
        return None if args[0] == "ls-files" else real(path, args, env, stdin)

    monkeypatch.setattr(checkout_tree, "_listed", unlistable)
    with caplog.at_level(logging.WARNING, logger=checkout_tree.__name__):
        tree = checkout_tree.working_tree(repo, run_git(repo, "rev-parse", "HEAD"))

    assert _paths(repo, tree) == {".gitignore", "tracked.txt"}
    assert "could not be listed" in caplog.text


@pytest.mark.parametrize("staged_local", [".env", ".claude/settings.local.json"])
def test_a_local_setting_the_run_already_staged_is_taken_out_of_the_index_and_named(
    repo: Path, staged_local: str, caplog: pytest.LogCaptureFixture
) -> None:
    run_git(repo, "add", staged_local)

    with caplog.at_level(logging.WARNING, logger=checkout_tree.__name__):
        assert checkout_tree.stage_carried(repo)

    staged = set(run_git(repo, "diff", "--cached", "--name-only").splitlines())
    assert staged == {"tracked.txt", "src/new.py"}
    assert staged_local in caplog.text
    assert (repo / staged_local).read_text(encoding="utf-8") == "machine-only-value\n"
    assert staged_local not in _paths(repo, checkout_tree.working_tree(repo, run_git(repo, "rev-parse", "HEAD")))


@pytest.mark.parametrize("name", [":(exclude)notes.txt", ":!notes.txt", ":(top)notes.txt"])
def test_a_file_named_like_pathspec_magic_is_staged_as_itself(repo: Path, name: str) -> None:
    (repo / "notes.txt").write_text("notes\n", encoding="utf-8")
    (repo / name).write_text("data\n", encoding="utf-8")

    assert checkout_tree.stage_carried(repo)

    staged = set(run_git(repo, "diff", "--cached", "--name-only", "-z").split("\0")) - {""}
    assert staged == {"tracked.txt", "src/new.py", "notes.txt", name}


@pytest.mark.parametrize("local", ["pkg/.envrc", "Claude.Local.md", "docs/CLAUDE.local.md", "app/.VSCode/x.json"])
def test_a_local_setting_is_known_by_its_name_anywhere_and_in_any_case(repo: Path, local: str) -> None:
    (repo / local).parent.mkdir(parents=True, exist_ok=True)
    (repo / local).write_text("machine-only-value\n", encoding="utf-8")

    assert checkout_tree.stage_carried(repo)

    assert local not in run_git(repo, "diff", "--cached", "--name-only").splitlines()
    assert local not in _paths(repo, checkout_tree.working_tree(repo, run_git(repo, "rev-parse", "HEAD")))
