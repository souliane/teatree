"""A contained git reads the configuration it was judged on, whatever the checkout's files hold once it starts."""

import contextlib
import os
import subprocess
from pathlib import Path

import pytest

from teatree.utils.git_containment import control_plane, repository
from teatree.utils.git_containment.drift import ConfigDriftError, Quarantine
from teatree.utils.git_containment.judged_config import COPIES_DIR
from teatree.utils.git_containment.keying import STATE_PARTS
from teatree.utils.run import CommandFailedError, run_allowed_to_fail, run_checked
from tests._checkout_with_local_config import executable, recording_script
from tests._control_plane import enter_control_plane
from tests._git_repo import git_identity_env, make_git_repo, run_git

NO_HELPER = ["-c", "credential.helper="]


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    enter_control_plane(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    repo = make_git_repo(tmp_path / "checkout")
    (repo / "f.txt").write_text("one\n", encoding="utf-8")
    run_git(repo, "add", "f.txt")
    run_git(repo, "commit", "-q", "-m", "f")
    return repo


def _fired(marker: Path) -> list[str]:
    return marker.read_text(encoding="utf-8").split() if marker.exists() else []


def _diff_external(checkout: Path, script: Path) -> None:
    run_git(checkout, "config", "diff.external", str(script))


def _included(checkout: Path, script: Path) -> None:
    included = checkout.parent / "included"
    included.write_text(f"[diff]\n\texternal = {script}\n", encoding="utf-8")
    run_git(checkout, "config", "include.path", str(included))


def _named_filter(checkout: Path, script: Path) -> None:
    run_git(checkout, "config", "filter.late.clean", str(script))
    (checkout / ".git" / "info" / "attributes").write_text("* filter=late\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("written", "verb"),
    [(_diff_external, ["diff"]), (_included, ["diff"]), (_named_filter, ["add", "f.txt"])],
    ids=["external-diff", "include", "filter-named-by-info-attributes"],
)
def test_what_the_checkout_writes_after_the_git_was_prepared_never_runs(
    checkout: Path, tmp_path: Path, written: object, verb: list[str]
) -> None:
    marker = tmp_path / "marker"
    recording_script(tmp_path / "late.sh", marker, "late")
    (checkout / "f.txt").write_text("two\n", encoding="utf-8")
    prepared = control_plane.prepare(["git", *NO_HELPER, *verb], env=git_identity_env(), cwd=checkout, timeout=None)

    written(checkout, tmp_path / "late.sh")  # type: ignore[operator]
    subprocess.run(prepared.argv, cwd=checkout, env=prepared.env, capture_output=True, check=False, timeout=60)
    with contextlib.suppress(ConfigDriftError):
        prepared.settle()

    assert _fired(marker) == []


@pytest.mark.parametrize("linked", [False, True], ids=["fifo", "link-to-fifo"])
def test_a_configuration_that_is_a_pipe_starts_no_git(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    monkeypatch.setattr(repository, "LOCATE_SECONDS", 1.0)
    config = checkout / ".git" / "config"
    config.unlink()
    fifo = config.with_name("config.fifo") if linked else config
    os.mkfifo(fifo)
    if linked:
        config.symlink_to(fifo)

    done = run_allowed_to_fail(["git", *NO_HELPER, "diff"], cwd=checkout, timeout=60, expected_codes=None)

    assert done.returncode == control_plane.REFUSED_STATUS


def test_a_file_git_would_read_that_is_not_a_regular_file_is_refused_by_name(checkout: Path) -> None:
    os.mkfifo(checkout / ".git" / "config.worktree")

    done = run_allowed_to_fail(["git", *NO_HELPER, "config", "--list"], cwd=checkout, timeout=60, expected_codes=None)

    assert done.returncode == control_plane.REFUSED_STATUS
    assert "config.worktree is not a regular file" in done.stderr


def _copies(home: Path) -> list[Path]:
    copies = home.joinpath(*STATE_PARTS, COPIES_DIR)
    return sorted(copies.iterdir()) if copies.is_dir() else []


def test_what_git_itself_writes_reaches_the_checkout_and_the_copy_is_removed(checkout: Path, tmp_path: Path) -> None:
    run_checked(["git", *NO_HELPER, "branch", "--track", "side", "main"], cwd=checkout)
    assert run_git(checkout, "config", "branch.side.merge").strip() == "refs/heads/main"

    run_checked(["git", *NO_HELPER, "branch", "-D", "side"], cwd=checkout)
    run_checked(["git", *NO_HELPER, "pack-refs", "--all"], cwd=checkout)

    assert "branch.side" not in run_git(checkout, "config", "--list")
    assert (checkout / ".git" / "packed-refs").is_file()
    assert _copies(tmp_path / "home") == []


def test_a_worktree_added_from_the_copy_is_registered_with_the_checkout(checkout: Path, tmp_path: Path) -> None:
    added = tmp_path / "added"

    run_checked(["git", *NO_HELPER, "worktree", "add", "-b", "topic", str(added)], cwd=checkout)
    listed = run_checked(["git", *NO_HELPER, "worktree", "list", "--porcelain"], cwd=checkout).stdout

    assert f"worktree {checkout.resolve()}" in listed
    assert run_git(added, "rev-parse", "--abbrev-ref", "HEAD").strip() == "topic"
    run_checked(["git", *NO_HELPER, "worktree", "remove", str(added)], cwd=checkout)
    assert not added.exists()


def test_a_worktrees_own_settings_still_apply_from_the_copy(checkout: Path) -> None:
    run_git(checkout, "config", "extensions.worktreeConfig", "true")
    run_git(checkout, "config", "--worktree", "user.name", "Only Here")
    run_git(checkout, "config", "--worktree", "user.email", "here@example.com")

    identity = run_checked(["git", *NO_HELPER, "var", "GIT_COMMITTER_IDENT"], cwd=checkout).stdout

    assert identity.startswith("Only Here <here@example.com>")
    assert run_git(checkout, "config", "extensions.worktreeConfig").strip() == "true"


@pytest.mark.parametrize("runner", [run_checked, run_allowed_to_fail], ids=["checked", "allowed-to-fail"])
def test_a_git_stopped_at_its_deadline_still_has_its_checkout_read_again(
    checkout: Path, tmp_path: Path, runner: object
) -> None:
    script = tmp_path / "slow.sh"
    executable(script, "git config filter.late.clean cat\nexec sleep 5 >/dev/null 2>&1 </dev/null")
    cmd = ["git", *NO_HELPER, "-c", f"alias.slow=!{script}", "slow"]

    with pytest.raises((ConfigDriftError, subprocess.TimeoutExpired, CommandFailedError)):
        runner(cmd, cwd=checkout, timeout=1)  # type: ignore[operator]

    later = run_allowed_to_fail(["git", *NO_HELPER, "status"], cwd=checkout, expected_codes=None)
    assert later.returncode == control_plane.REFUSED_STATUS
    assert "quarantined" in later.stderr


@pytest.mark.parametrize("named", ["by-option", "by-folder", "by-a-folder-in-it"])
def test_a_bare_repository_stays_bare_and_keeps_no_reflog(checkout: Path, tmp_path: Path, named: str) -> None:
    bare = make_git_repo(tmp_path / "bare.git", bare=True)
    git = {
        "by-option": ["git", "-C", str(tmp_path), "--git-dir", str(bare)],
        "by-folder": ["git", "-C", str(bare)],
        "by-a-folder-in-it": ["git", "-C", str(bare / "refs")],
    }[named]

    run_checked([*git, "fetch", "-q", str(checkout), "HEAD:refs/heads/fetched"])

    assert run_git(bare, "rev-parse", "fetched") == run_git(checkout, "rev-parse", "HEAD")
    assert not (bare / "logs").exists()


def test_a_repository_made_from_inside_a_checkout_is_one_of_its_own(checkout: Path, tmp_path: Path) -> None:
    before = (checkout / ".git" / "config").read_bytes()

    run_checked(["git", "-C", str(checkout), "init", "-q", "-b", "main", str(tmp_path / "made")])
    run_checked(["git", "-C", str(checkout), "clone", "-q", str(checkout), str(tmp_path / "cloned")])

    assert run_git(tmp_path / "made", "rev-parse", "--git-common-dir") == ".git"
    assert run_git(tmp_path / "cloned", "rev-parse", "HEAD") == run_git(checkout, "rev-parse", "HEAD")
    assert run_git(tmp_path / "cloned", "remote", "get-url", "origin") == str(checkout)
    assert (checkout / ".git" / "config").read_bytes() == before


def test_a_worktree_file_git_leaves_out_is_no_change_of_the_configuration(checkout: Path) -> None:
    run_git(checkout, "config", "extensions.worktreeConfig", "true")
    run_git(checkout, "sparse-checkout", "disable")
    run_git(checkout, "config", "--unset-all", "extensions.worktreeConfig")
    assert "sparseCheckout" in (checkout / ".git" / "config.worktree").read_text(encoding="utf-8")

    for _ in range(2):
        assert run_checked(["git", "-C", str(checkout), "remote"]).stdout == ""

    assert Quarantine.records() == []
