"""Tests for the ``t3 teatree pr-chain ensure-worktree`` management command."""

import io
import json
import os
import subprocess
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from teatree.core.models import Ticket, Worktree


def _hermetic_env() -> dict[str, str]:
    """Env with all GIT_* vars stripped.

    Under the pre-commit ``pytest`` hook the outer ``git commit`` exports
    ``GIT_DIR`` / ``GIT_INDEX_FILE`` / ``GIT_WORK_TREE``; inherited, they
    hijack the tmp-repo git calls here. Scrub them so the fixture is hermetic.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=_hermetic_env())


def _make_linked_worktree(parent: Path, branch: str) -> Path:
    """Create a real ``git worktree add`` linked worktree (``.git`` is a file)."""
    main = parent / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "config", "user.email", "t@t.co")
    _git(main, "config", "user.name", "t")
    _git(main, "commit", "-q", "--allow-empty", "-m", "init")
    wt = parent / "wt-mr2"
    _git(main, "worktree", "add", "-q", str(wt), "-b", branch)
    return wt


def _make_shipped_ticket(issue_url: str = "https://example.com/work_items/74") -> Ticket:
    ticket = Ticket.objects.create(
        overlay="example",
        issue_url=issue_url,
        repos=["example-product"],
        extra={"branch": "ac/chain-1"},
    )
    ticket.state = Ticket.State.PR_OPENED
    ticket.save(update_fields=["state"])
    return ticket


class TestEnsureWorktreeCommand(TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.wt_dir = _make_linked_worktree(self.tmp, "ac/chain-mr2")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_attaches_worktree_to_shipped_ticket(self) -> None:
        ticket = _make_shipped_ticket()
        with pytest.raises(SystemExit) as exc_info:
            call_command(
                "pr_chain",
                "ensure-worktree",
                str(ticket.pk),
                repo="example-product",
                worktree_path=str(self.wt_dir),
            )
        assert exc_info.value.code == 0
        attached = Worktree.objects.filter(ticket=ticket).first()
        assert attached is not None
        assert attached.branch == "ac/chain-mr2"
        assert attached.repo_path == "example-product"
        assert (attached.extra or {}).get("worktree_path") == str(self.wt_dir.resolve())

    def test_auto_detects_branch_from_linked_worktree(self) -> None:
        # `git worktree add` writes `.git` as a *file* (gitdir pointer), so
        # the branch must be detected via git, not by reading `.git/HEAD`.
        ticket = _make_shipped_ticket("https://example.com/work_items/75")
        with pytest.raises(SystemExit) as exc_info:
            call_command(
                "pr_chain",
                "ensure-worktree",
                str(ticket.pk),
                repo="example-product",
                worktree_path=str(self.wt_dir),
            )
        assert exc_info.value.code == 0
        attached = Worktree.objects.get(ticket=ticket)
        assert attached.branch == "ac/chain-mr2"

    def test_explicit_branch_overrides_head_detection(self) -> None:
        ticket = _make_shipped_ticket("https://example.com/work_items/77")
        with pytest.raises(SystemExit) as exc_info:
            call_command(
                "pr_chain",
                "ensure-worktree",
                str(ticket.pk),
                repo="example-product",
                worktree_path=str(self.wt_dir),
                branch="ac/explicit",
            )
        assert exc_info.value.code == 0
        assert Worktree.objects.filter(ticket=ticket, branch="ac/explicit").exists()

    def test_emits_json_with_flag(self) -> None:
        ticket = _make_shipped_ticket("https://example.com/work_items/79")
        buf = io.StringIO()
        with pytest.raises(SystemExit), redirect_stdout(buf):
            call_command(
                "pr_chain",
                "ensure-worktree",
                str(ticket.pk),
                repo="example-product",
                worktree_path=str(self.wt_dir),
                json_output=True,
                stdout=buf,
            )
        out = buf.getvalue().strip()
        payload = json.loads(out)
        assert payload["adopted"] is True
        assert payload["ticket_id"] == ticket.pk
        assert payload["branch"] == "ac/chain-mr2"
        assert payload["worktree_id"] is not None

    def test_unknown_ticket_raises_command_error(self) -> None:
        with pytest.raises(CommandError):
            call_command(
                "pr_chain",
                "ensure-worktree",
                "9999",
                repo="example-product",
                worktree_path=str(self.wt_dir),
            )

    def test_non_terminal_ticket_exits_one(self) -> None:
        ticket = Ticket.objects.create(
            overlay="example",
            issue_url="https://example.com/work_items/83",
            extra={"branch": "ac/chain-1"},
        )
        with pytest.raises(SystemExit) as exc_info:
            call_command(
                "pr_chain",
                "ensure-worktree",
                str(ticket.pk),
                repo="example-product",
                worktree_path=str(self.wt_dir),
            )
        assert exc_info.value.code == 1
        assert Worktree.objects.filter(ticket=ticket).count() == 0

    def test_missing_branch_and_no_head_raises(self) -> None:
        ticket = _make_shipped_ticket("https://example.com/work_items/86")
        no_git = self.tmp / "no-git"
        no_git.mkdir()
        with pytest.raises(CommandError, match="could not detect branch"):
            call_command(
                "pr_chain",
                "ensure-worktree",
                str(ticket.pk),
                repo="example-product",
                worktree_path=str(no_git),
            )

    def test_missing_repo_raises(self) -> None:
        ticket = _make_shipped_ticket("https://example.com/work_items/88")
        with pytest.raises(CommandError, match="--repo is required"):
            call_command(
                "pr_chain",
                "ensure-worktree",
                str(ticket.pk),
                worktree_path=str(self.wt_dir),
            )

    def test_missing_worktree_path_raises(self) -> None:
        ticket = _make_shipped_ticket("https://example.com/work_items/89")
        with pytest.raises(CommandError, match="--worktree-path is required"):
            call_command(
                "pr_chain",
                "ensure-worktree",
                str(ticket.pk),
                repo="example-product",
            )

    def test_resolves_by_issue_url(self) -> None:
        ticket = _make_shipped_ticket("https://example.com/work_items/87")
        with pytest.raises(SystemExit) as exc_info:
            call_command(
                "pr_chain",
                "ensure-worktree",
                "https://example.com/work_items/87",
                repo="example-product",
                worktree_path=str(self.wt_dir),
            )
        assert exc_info.value.code == 0
        assert Worktree.objects.filter(ticket=ticket).exists()
