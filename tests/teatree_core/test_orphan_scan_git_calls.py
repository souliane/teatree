import json
from collections.abc import Callable
from io import StringIO
from pathlib import Path

import pytest

from teatree.core.forge_pr_probe import PrProbe
from teatree.core.gates import orphan_guard
from teatree.core.gates.forge_scan_index import branch_scan_scope
from teatree.core.machine_output import call_command_streamed
from teatree.core.models import Ticket, Worktree
from tests._cleanup_proof_kit import Repo, install_recording_git, run_git

MERGED = ("br-aaa", "br-bbb", "br-ccc", "br-ddd")
AHEAD = "br-ahead"
SQUASHED = "br-squashed"
GONE = "br-gone"


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    repo = Repo("project", tmp_path, tmp_path / "workspace")
    for name in MERGED:
        run_git(repo.clone, "branch", name, "main")
    for name in (AHEAD, SQUASHED):
        run_git(repo.clone, "switch", "-q", "-c", name, "main")
        (repo.clone / f"{name}.txt").write_text(name, encoding="utf-8")
        run_git(repo.clone, "add", "-A")
        run_git(repo.clone, "commit", "-q", "-m", f"work on {name}")
    run_git(repo.clone, "push", "-q", "origin", SQUASHED)
    run_git(repo.clone, "switch", "-q", "main")
    repo.squash_merge(SQUASHED)
    repo.fetch()
    for number, name in enumerate((*MERGED, AHEAD, SQUASHED, GONE), start=1):
        Worktree.objects.create(
            ticket=Ticket.objects.create(issue_url=f"https://example.test/issues/{number}"),
            repo_path="project",
            branch=name,
            overlay="no-such-overlay",
            extra={"clone_path": str(repo.clone)},
        )
    monkeypatch.setattr(orphan_guard, "clone_root", lambda: repo.workspace)
    monkeypatch.setattr(orphan_guard, "find_open_pr_for_branch", lambda *_a, **_k: PrProbe.none())
    return repo


def _list_orphans() -> list[dict[str, object]]:
    stream = StringIO()
    call_command_streamed("workspace", "list-orphans", "--json", stream=stream)
    return json.loads(stream.getvalue())


class TestOrphanScanGitCalls:
    @pytest.mark.django_db(transaction=True)
    def test_a_scan_names_the_same_orphans_whatever_the_read_path(self, scene: Repo) -> None:
        branches = (*MERGED, AHEAD, SQUASHED, GONE)
        clone = str(scene.clone)
        per_branch = {name: orphan_guard.classify_branch(clone, name) for name in branches}
        with branch_scan_scope():
            scoped = {name: orphan_guard.classify_branch(clone, name) for name in branches}
        assert scoped == per_branch
        assert {name: report.status for name, report in per_branch.items() if report.is_orphan} == {
            AHEAD: orphan_guard.BranchStatus.UNPUSHED_ORPHAN
        }
        assert per_branch[GONE].status is orphan_guard.BranchStatus.BRANCH_MISSING
        assert all(per_branch[name].status is orphan_guard.BranchStatus.SYNCED for name in MERGED)

    @pytest.mark.django_db(transaction=True)
    def test_a_branch_already_on_main_costs_the_scan_no_git_call_of_its_own(
        self, scene: Repo, git_calls: Callable[[], list[str]]
    ) -> None:
        entries = _list_orphans()

        assert [(entry["branch"], entry["status"]) for entry in entries] == [(AHEAD, "unpushed_orphan")]
        calls = git_calls()
        assert not [call for call in calls if any(name in call for name in MERGED)]
        assert len([call for call in calls if "symbolic-ref" in call]) == 1

    @pytest.mark.django_db(transaction=True)
    def test_a_scan_whose_merged_listing_fails_classifies_each_branch_on_its_own(
        self, scene: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        branches = (*MERGED, AHEAD, SQUASHED, GONE)
        clone = str(scene.clone)
        per_branch = {name: orphan_guard.classify_branch(clone, name) for name in branches}
        git_calls = install_recording_git(tmp_path, monkeypatch, refuse="--merged=")

        with branch_scan_scope():
            scoped = {name: orphan_guard.classify_branch(clone, name) for name in branches}

        assert scoped == per_branch
        calls = git_calls()
        assert [call for call in calls if "--merged=" in call]
        assert [call for call in calls if any(name in call for name in MERGED)]
