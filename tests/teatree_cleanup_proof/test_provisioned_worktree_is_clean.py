import os
import shutil
import subprocess
from pathlib import Path

import pytest

from teatree.cleanup_proof import generated_files
from teatree.core.cleanup.cleanup import _EffectiveTarget
from teatree.core.cleanup.working_tree_dirt import WorkingTreeDirt, working_tree_dirt
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.worktree_env import EnvrcProvenance

pytestmark = pytest.mark.django_db

REPO_GITIGNORE = Path(__file__).resolve().parents[2] / ".gitignore"
RECEIPTED_FILES = (".t3-docker-entrypoint.sh", "docker-compose.override.yml")


@pytest.fixture
def worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A committed checkout carrying this repo's real ``.gitignore``, with no user-level ignore rules."""
    for key in [key for key in os.environ if key.startswith("GIT_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    root = tmp_path / "checkout"
    root.mkdir()
    shutil.copy(REPO_GITIGNORE, root / ".gitignore")
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@example.test"],
        ["config", "user.name", "t"],
        ["add", "-A"],
        ["commit", "-q", "-m", "initial"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return root


def _provision(worktree: Path) -> None:
    Worktree.objects.create(
        overlay="t3-teatree",
        ticket=Ticket.objects.create(overlay="t3-teatree"),
        repo_path="myrepo",
        branch="main",
        extra={"worktree_path": str(worktree)},
    )
    (worktree / ".envrc").write_text("use_t3\n", encoding="utf-8")
    EnvrcProvenance.record(worktree, ["use_t3"])
    for name in RECEIPTED_FILES:
        generated_files.write_text_if_absent(worktree, worktree / name, "generated\n")


def _dirt(worktree: Path) -> WorkingTreeDirt:
    target = _EffectiveTarget(ref="HEAD", probe_repo=str(worktree), branch_to_delete="main", label="main")
    return working_tree_dirt(str(worktree), target)


class TestAProvisionedWorktreeHoldsNoRealWork:
    def test_the_files_provisioning_writes_into_the_root_do_not_keep_the_worktree(self, worktree: Path) -> None:
        _provision(worktree)

        dirt = _dirt(worktree)

        assert dirt.paths == ()
        assert dirt.proven

    def test_a_file_provisioning_did_not_write_still_keeps_it(self, worktree: Path) -> None:
        _provision(worktree)
        (worktree / "notes.md").write_text("real work\n", encoding="utf-8")

        assert _dirt(worktree).paths == ("notes.md",)

    def test_a_provisioning_file_edited_afterwards_keeps_the_worktree(self, worktree: Path) -> None:
        _provision(worktree)
        (worktree / "docker-compose.override.yml").write_text("hand edited\n", encoding="utf-8")

        assert _dirt(worktree).paths == ("docker-compose.override.yml",)

    def test_provisioning_files_nothing_receipted_keep_the_worktree(self, worktree: Path) -> None:
        for name in RECEIPTED_FILES:
            (worktree / name).write_text("generated\n", encoding="utf-8")

        assert _dirt(worktree).paths == RECEIPTED_FILES
