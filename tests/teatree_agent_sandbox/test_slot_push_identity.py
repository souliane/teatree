import os
import subprocess
from pathlib import Path

import pytest

from teatree.agent_sandbox import push_gates
from teatree.core.forge_push import push_branch
from teatree.core.models import Ticket, Worktree
from teatree.hooks.repo_visibility_cli import visibility_for_remote
from teatree.utils.git_containment import keying
from tests._control_plane import enter_control_plane, measured_places
from tests._repository_copies import stand_local_paths_for_the_forge


class TestSlotPushIdentity:
    @pytest.mark.django_db
    def test_slot_identity_pushes_when_remote_visibility_is_undetermined(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "workspace" / "work"
        remote = tmp_path / "remote.git"
        repo.mkdir(parents=True)
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        environment.update(
            GIT_AUTHOR_NAME="example-factory",
            GIT_AUTHOR_EMAIL="example-factory@example.net",
            GIT_COMMITTER_NAME="example-factory",
            GIT_COMMITTER_EMAIL="example-factory@example.net",
        )
        for args in (
            ["init", "--bare", str(remote)],
            ["init", "-b", "topic", str(repo)],
            ["-C", str(repo), "remote", "add", "origin", str(remote)],
            ["-C", str(repo), "commit", "--allow-empty", "-m", "work from the slot"],
        ):
            subprocess.run(
                ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                env=environment,
                check=True,
                capture_output=True,
            )
        enter_control_plane(monkeypatch)
        stand_local_paths_for_the_forge(monkeypatch)
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://example.test/work_items/9")
        Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="acme/widget",
            branch="topic",
            extra={"worktree_path": str(repo)},
        )
        monkeypatch.setenv(keying.CWD_ROOT_SETTING, str(repo.parent))
        measured_places(monkeypatch, 1)
        monkeypatch.setenv(
            push_gates.GATES_DIR_SETTING,
            str(Path(__file__).resolve().parents[2] / "scripts/hooks"),
        )
        assert visibility_for_remote(str(remote), live=True) == "UNKNOWN"
        outcome = push_branch(repo=str(repo), remote="origin", branch="topic")

        assert outcome.ok, outcome.detail
        pushed = subprocess.run(
            ["git", "--git-dir", str(remote), "show", "-s", "--format=%an <%ae>|%cn <%ce>", "topic"],
            env=environment,
            check=True,
            capture_output=True,
            text=True,
        )
        assert (
            pushed.stdout.strip()
            == "example-factory <example-factory@example.net>|example-factory <example-factory@example.net>"
        )
