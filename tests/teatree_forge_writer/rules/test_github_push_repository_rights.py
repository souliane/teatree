from collections.abc import Sequence
from pathlib import Path

import pytest

from teatree.forge_writer.rules.push import push_refusal
from tests._declared_repos import FORMER_GROUP_ACTIONS, declare, entry
from tests._git_repo import make_git_repo, run_git, run_git_captured

PROJECT = "example-team/example-project"
REMOTE = f"https://github.com/{PROJECT}.git"
PUSH_ARGS = ("origin", "HEAD:refs/heads/factory/topic")


def test_a_network_destination_without_a_forge_is_refused_before_a_dry_run(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "checkout")
    run_git(repo, "remote", "add", "origin", "ssh://example.invalid/team/project.git")

    def read(*args: str) -> tuple[int, str]:
        result = run_git_captured(repo, *args)
        return result.returncode, result.stdout

    def dry_run(_arguments: Sequence[str]) -> tuple[int, str]:
        pytest.fail("the destination must be known before a dry run")

    assert "supported forge" in push_refusal(read, dry_run, PUSH_ARGS, lambda _project: None)


@pytest.mark.parametrize(
    ("former_group", "blocked"),
    [("bot-authored", False), ("colleague", True), ("other engineering", False), ("operations", False)],
)
@pytest.mark.parametrize("path", [".github/workflows/check.yml", "ci/support.yml", "docs/readme.md"])
def test_raw_push_applies_github_ci_rights(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str, former_group: str, *, blocked: bool
) -> None:
    actions = list(FORMER_GROUP_ACTIONS[former_group])
    declared = {"protected_ci_files": ["ci/support.yml"]} if blocked else {}
    declare(monkeypatch, [entry("project", PROJECT, forge="github", actions=actions, **declared)])
    repo = make_git_repo(tmp_path / "checkout")
    run_git(repo, "remote", "add", "origin", REMOTE)
    tip = run_git(repo, "rev-parse", "HEAD")
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("changed\n")
    run_git(repo, "add", path)
    run_git(repo, "commit", "-m", "change file")

    def read(*args: str) -> tuple[int, str]:
        if args == ("ls-remote", REMOTE, "HEAD"):
            return 0, f"{tip}\tHEAD\n"
        result = run_git_captured(repo, *args)
        return result.returncode, result.stdout

    def dry_run(_arguments: Sequence[str]) -> tuple[int, str]:
        return 0, f"To {REMOTE}\n*\tHEAD:refs/heads/factory/topic\t[new branch]\nDone\n"

    reason = push_refusal(read, dry_run, PUSH_ARGS, lambda _project: None)

    if not blocked or path.startswith("docs/"):
        assert reason == ""
    else:
        assert path in reason
        assert "CI definition" in reason
