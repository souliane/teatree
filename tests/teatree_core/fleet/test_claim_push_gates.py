"""Fleet claim pushes preserve the default branch root through a real pre-push hook."""

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from teatree.core.fleet import claim as fleet_claim
from teatree.utils.git_forge import repository_of
from tests._control_plane import enter_control_plane
from tests._declared_repos import declare, entry
from tests._repository_copies import FORGE_URL, serve_forge_address
from tests._test_home import home_under

from ._git_origin import FIXTURE_IDENTITY, as_other_instance, empty_tree, git, init_bare, init_client, ref_sha

_WORK_KEY = "https://github.com/acme/widget/issues/7"

_ROOT_CONTINUITY_HOOK = """#!/bin/sh
expected=$(git rev-list --max-parents=0 refs/remotes/origin/main) || exit 1
while read -r lref lsha rref rsha; do
    [ "$lsha" = "0000000000000000000000000000000000000000" ] && continue
    roots=$(git rev-list --max-parents=0 "$lsha") || exit 1
    [ "$roots" = "$expected" ] || { echo "root-continuity: $lsha has root $roots, not $expected" >&2; exit 1; }
done
exit 0
"""


def _with_root_continuity_hook(client: Path) -> Path:
    hook = client / ".git" / "hooks" / "pre-push"
    hook.write_text(_ROOT_CONTINUITY_HOOK, encoding="utf-8")
    hook.chmod(0o755)
    return client


def _parentless_commit(repo: Path) -> str:
    return git(repo, *FIXTURE_IDENTITY, "commit-tree", empty_tree(repo), "-m", "parentless")


def test_every_claim_push_passes_a_root_continuity_pre_push_hook(tmp_path: Path) -> None:
    bare = init_bare(tmp_path / "origin.git")
    holder = _with_root_continuity_hook(init_client(tmp_path / "holder", bare))
    with pytest.raises(subprocess.CalledProcessError) as control:
        git(holder, "push", "origin", f"{_parentless_commit(holder)}:refs/teatree/claims/control")
    assert "root-continuity" in control.value.stderr

    held = fleet_claim.acquire(_WORK_KEY, repo=str(holder), ttl_seconds=10.0, now=1000.0)
    assert held is not None
    beat = fleet_claim.heartbeat(held, repo=str(holder), now=1001.0)
    assert isinstance(beat, fleet_claim.Claim)
    with as_other_instance(tmp_path / "rival-data"):
        rival = _with_root_continuity_hook(init_client(tmp_path / "rival", bare))
        stolen = fleet_claim.steal_if_expired(_WORK_KEY, repo=str(rival), ttl_seconds=10.0, now=5000.0)
    assert stolen is not None
    legacy_tip = _parentless_commit(bare)
    git(bare, "update-ref", stolen.ref, legacy_tip)
    healed = fleet_claim.heartbeat(replace(stolen, sha=legacy_tip), repo=str(rival), now=5001.0)

    assert isinstance(healed, fleet_claim.Claim)
    assert ref_sha(bare, stolen.ref) == healed.sha


def _forge_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A bare origin at a forge address and a clone of it, where runs write the checkouts."""
    for name, value in {
        "HOME": str(tmp_path / "home"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }.items():
        monkeypatch.setenv(name, value)
    home_under(tmp_path)
    bare = init_bare(serve_forge_address(tmp_path, monkeypatch))
    holder = init_client(tmp_path / "holder", bare)
    git(holder, "remote", "set-url", "origin", FORGE_URL)
    declare(monkeypatch, [entry("widget", repository_of(FORGE_URL).partition("/")[2], forge="github")])
    return bare, holder


def _contained(monkeypatch: pytest.MonkeyPatch) -> None:
    enter_control_plane(monkeypatch)


def _recording_pre_push(client: Path, log: Path) -> Path:
    hook = client / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\necho pre-push >> '{log}'\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    return client


def test_where_runs_write_the_clones_a_claim_record_lands_without_the_clones_hook_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, holder = _forge_holder(tmp_path, monkeypatch)
    log = tmp_path / "hook.log"
    _recording_pre_push(holder, log)
    _contained(monkeypatch)

    held = fleet_claim.acquire(_WORK_KEY, repo=str(holder), ttl_seconds=10.0, now=1000.0)
    assert held is not None
    beat = fleet_claim.heartbeat(held, repo=str(holder), now=1001.0)
    assert isinstance(beat, fleet_claim.Claim)
    fleet_claim.release(beat, repo=str(holder))

    assert ref_sha(bare, beat.ref) == ""
    assert not log.exists()


def _tree_with_a_file(repo: Path) -> str:
    (repo / "added").write_text("added\n", encoding="utf-8")
    git(repo, "add", "added")
    return git(repo, "write-tree")


@pytest.mark.parametrize(
    ("ref", "carries_a_file"),
    [("refs/teatree/claims/other", True), ("refs/heads/elsewhere", False)],
    ids=["a-commit-that-adds-a-file", "a-ref-outside-the-claims"],
)
def test_a_push_that_is_not_a_claim_record_keeps_the_clones_hook_and_is_refused_where_it_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, *, carries_a_file: bool
) -> None:
    bare, holder = _forge_holder(tmp_path, monkeypatch)
    log = tmp_path / "hook.log"
    tree = _tree_with_a_file(holder) if carries_a_file else empty_tree(holder)
    sha = git(holder, *FIXTURE_IDENTITY, "commit-tree", tree, "-p", git(holder, "rev-parse", "origin/main"), "-m", "{}")
    _recording_pre_push(holder, log)
    _contained(monkeypatch)

    with fleet_claim._ephemeral_odb(str(holder), "origin", {}) as scope:
        pushed = fleet_claim._try_create(scope, sha, ref)

    assert pushed.returncode != 0
    assert "Hooks" in pushed.stderr
    assert ref_sha(bare, ref) == ""
    assert not log.exists()
