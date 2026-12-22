import os
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TransactionTestCase

from teatree.agents.docs_refresh_input import batch_for_task
from teatree.core.management.commands.workspace import Command
from teatree.core.models import Task, Worktree
from teatree.loop.scanners.docs_refresh import DocsRefreshScanner
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX
from tests._docs_refresh import make_mapped_repository
from tests._git_repo import make_git_repo, run_git
from tests.teatree_core.conftest import CommandOverlay
from tests.teatree_loop.scanners.test_docs_refresh import Forge


class RefreshOverlay(CommandOverlay):
    def get_repos(self) -> list[str]:
        return ["project"]


class TestDocsRefreshWorkspace(TransactionTestCase):
    @pytest.fixture(autouse=True)
    def _fixture_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def test_sanctioned_ticket_cli_provisions_registered_checkout(self) -> None:
        for key in tuple(os.environ):
            if key.startswith("GIT_"):
                self.monkeypatch.delenv(key)
        home = Path.home()
        repository = make_mapped_repository(home / "workspace/project")
        overlay = RefreshOverlay()
        with patch("teatree.core.overlay_loader._discover_overlays", return_value={"refresh": overlay}):
            self.monkeypatch.setenv("T3_OVERLAY_NAME", "refresh")
            scanner = DocsRefreshScanner(root=repository, overlay_name="refresh", host=Forge())
            scanner.scan()
            task = Task.objects.get(phase="docs_refresh")
            frozen = batch_for_task(task, root=repository)
            branch = DOCS_REFRESH_BRANCH_PREFIX + frozen["batch_id"]
            # The local bare remote exercises the real fetch and worktree creation without a network dependency.
            origin = make_git_repo(home / "origin.git", bare=True)
            run_git(repository, "remote", "set-url", "origin", str(origin))
            run_git(repository, "push", "origin", "main")
            Command().run_from_argv(
                [
                    "t3",
                    "workspace",
                    "ticket",
                    task.ticket.issue_url,
                    "--repos",
                    f"project:{branch}",
                    "--description",
                    "Weekly documentation refresh",
                ]
            )
            checkout = Worktree.objects.get(ticket=task.ticket)
            assert checkout.branch == branch
            assert Path(checkout.worktree_path).is_dir()
            assert run_git(Path(checkout.worktree_path), "branch", "--show-current") == branch
            assert "worktree " + checkout.worktree_path in run_git(repository, "worktree", "list", "--porcelain")
            run_git(repository, "remote", "set-url", "origin", "https://github.com/example/project.git")
            task.ticket.refresh_from_db()
            assert batch_for_task(task, root=Path(checkout.worktree_path)) == frozen
            assert task.ticket.state == "work_started"
            assert Task.objects.filter(phase="docs_refresh").count() == 1
