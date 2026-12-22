import os
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.backend_protocols import PrOpenState
from teatree.core.management.commands import _ensure_pr
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.runners.ship import PrSpecContext, ShipExecutor
from teatree.core.worktree.docs_refresh_publication import batch_for_checkout, publication_refusal
from teatree.core.worktree.docs_refresh_scope import verify_live_main
from teatree.docs_refresh_batch import build_batch
from teatree.quality.docs_history import stale_pages
from tests._docs_refresh import make_mapped_repository
from tests._git_repo import make_git_repo, run_git
from tests.factories import TaskFactory, TicketFactory, WorktreeFactory
from tests.teatree_core.conftest import CommandOverlay


class TestDocsRefreshPublication(TestCase):
    @pytest.fixture(autouse=True)
    def _checkout(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        for key in tuple(os.environ):
            if key.startswith("GIT_"):
                monkeypatch.delenv(key)
        self.root = make_mapped_repository(tmp_path)
        origin = make_git_repo(tmp_path / "upstream.git", bare=True)
        run_git(self.root, "remote", "set-url", "--push", "origin", str(origin))
        run_git(self.root, "push", "origin", "main")
        self.batch = build_batch(self.root, stale_pages(self.root))
        self.branch = "docs-refresh/" + self.batch["batch_id"]
        run_git(self.root, "checkout", "-b", self.branch)
        self.ticket = TicketFactory(
            overlay="example",
            issue_url=f"docs-refresh://example/{self.batch['batch_id']}",
            extra={"docs_refresh_batch": self.batch},
        )
        WorktreeFactory(
            ticket=self.ticket, repo_path="example/project", branch=self.branch, extra={"worktree_path": str(self.root)}
        )
        self.task = TaskFactory(ticket=self.ticket, phase="docs_refresh")
        self.host = MagicMock()
        self.host.current_user.return_value = "souliane"
        self.host.list_my_prs.return_value = []
        self.host.get_pr_open_state.return_value = PrOpenState.OPEN
        self.host.create_pr.return_value = {"web_url": "https://github.com/example/project/pull/41"}
        self.enterContext(
            patch("teatree.core.overlay_loader._discover_overlays", return_value={"example": CommandOverlay()})
        )
        self.enterContext(patch.object(_ensure_pr, "code_host_for_repo_from_overlay", return_value=self.host))
        monkeypatch.setenv("T3_OVERLAY_NAME", "example")
        yield
        self.ticket.delete()

    def _commit(self, path: str) -> None:
        (self.root / path).write_text("# Refreshed explanation\n")
        run_git(self.root, "add", "--", path)
        run_git(self.root, "commit", "-m", "docs: refresh explanation")
        run_git(self.root, "push", "origin", self.branch)

    def test_malformed_batch_holds_both_birthplaces_without_host_create(self) -> None:
        self._commit(self.batch["pages"][0]["path"])
        Ticket.objects.filter(pk=self.ticket.pk).update(extra={"docs_refresh_batch": {"version": 1}})
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "Documentation refresh held" in result["error"]
        spec = ShipExecutor.build_pr_spec(self.ticket, self.host, PrSpecContext(str(self.root), self.branch, {}))
        ship = ShipExecutor(self.ticket)._open_pr_and_record(self.ticket, self.host, spec)
        assert not ship.ok
        assert "Documentation refresh held" in ship.detail
        self.host.create_pr.assert_not_called()

    def test_committed_other_page_holds_ensure_command_and_ship_before_writes(self) -> None:
        self._commit("docs/p0.md")
        result = cast(
            "_ensure_pr.EnsurePrResult", call_command("pr", "ensure-pr", repo=str(self.root), branch=self.branch)
        )
        assert "docs/p0.md" in result["error"]
        checkout = Worktree(ticket=self.ticket, repo_path=str(self.root), branch=self.branch)
        refusal = ShipExecutor(self.ticket)._refusal_before_outward_write(self.ticket, self.host, checkout)
        assert refusal is not None
        assert not refusal.ok
        assert "docs/p0.md" in refusal.detail
        self.host.create_pr.assert_not_called()

    @pytest.mark.usefixtures("clean_guard_rails")
    def test_valid_completed_refresh_can_retry_normal_draft_creation(self) -> None:
        self._commit(self.batch["pages"][0]["path"])
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        assert batch_for_checkout(self.root) == self.batch
        self.host.list_my_prs.return_value = [{"source_branch": self.branch}]
        assert publication_refusal(self.root, self.branch, host=self.host) is None
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert result.get("url") == "https://github.com/example/project/pull/41", result
        spec = self.host.create_pr.call_args.args[0]
        assert spec.draft is True
        assert spec.branch == self.branch

    def test_another_refresh_pr_or_unreadable_forge_holds_creation(self) -> None:
        self._commit(self.batch["pages"][0]["path"])
        self.host.list_my_prs.return_value = [{"source_branch": "docs-refresh/another-batch"}]
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "another open documentation refresh PR" in result["error"]
        self.host.create_pr.assert_not_called()
        self.host.list_my_prs.return_value = None
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "unreadable PR list" in result["error"]
        self.host.create_pr.assert_not_called()
        self.host.current_user.return_value = ""
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "identity is unreadable" in result["error"]
        self.host.create_pr.assert_not_called()

    def test_ship_positive_uses_the_same_draft_and_scope_seams(self) -> None:
        self._commit(self.batch["pages"][0]["path"])
        spec = ShipExecutor.build_pr_spec(self.ticket, self.host, PrSpecContext(str(self.root), self.branch, {}))
        assert spec.draft is True
        result = ShipExecutor(self.ticket)._open_pr_and_record(self.ticket, self.host, spec)
        assert result.ok, result.detail
        self.host.create_pr.assert_called_once_with(spec)

    def test_another_ticket_cannot_publish_this_frozen_batch(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(issue_url="docs-refresh://example/another-batch")
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "batch does not belong to this ticket" in result["error"]
        self.host.create_pr.assert_not_called()

    def test_removing_a_selected_map_entry_holds_publication(self) -> None:
        selected = self.batch["pages"][0]["path"]
        mapping = self.root / "docs/docs-map.toml"
        chunks = mapping.read_text().split("[[page]]")
        mapping.write_text("[[page]]".join(chunk for chunk in chunks if f'path = "{selected}"' not in chunk))
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "selected documentation page is missing from map" in result["error"]
        self.host.create_pr.assert_not_called()

    def test_deleting_a_selected_page_holds_publication(self) -> None:
        (self.root / self.batch["pages"][0]["path"]).unlink()
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "documentation batch map selection changed" in result["error"]
        self.host.create_pr.assert_not_called()

    def test_publication_branch_argument_cannot_override_registered_custody(self) -> None:
        refusal = publication_refusal(self.root, "docs-refresh/another-batch", host=self.host)
        assert refusal is not None
        assert "publication branch differs from the batch" in refusal
        self.host.create_pr.assert_not_called()
        self.host.list_my_prs.assert_not_called()

    def test_nested_forge_head_allows_the_same_branch_retry(self) -> None:
        self.host.list_my_prs.return_value = [{"head_branch": {"ref": self.branch}}]
        assert publication_refusal(self.root, self.branch, host=self.host) is None

    def test_missing_forge_holds_refresh_but_does_not_affect_normal_branches(self) -> None:
        assert publication_refusal(self.root, self.branch) == "Documentation refresh held: forge backend is unavailable"
        assert publication_refusal(self.root, "feature/normal") is None

    def test_live_remote_main_rewrite_holds_both_publication_seams(self) -> None:
        self._commit(self.batch["pages"][0]["path"])
        assert publication_refusal(self.root, self.branch, host=self.host) is None
        cached = run_git(self.root, "rev-parse", "origin/main")
        tree = run_git(self.root, "rev-parse", "origin/main^{tree}")
        replacement = run_git(self.root, "commit-tree", tree, "-m", "Unrelated remote main")
        run_git(self.root, "push", "origin", replacement + ":refs/heads/replacement-main")
        remote = Path(run_git(self.root, "remote", "get-url", "--push", "origin"))
        run_git(remote, "update-ref", "refs/heads/main", replacement)
        assert run_git(self.root, "ls-remote", str(remote), "refs/heads/main").split()[0] == replacement
        assert run_git(self.root, "rev-parse", "origin/main") == cached
        refusal = publication_refusal(self.root, self.branch, host=self.host)
        assert refusal is not None
        assert "current remote main" in refusal
        assert _ensure_pr.refresh_scope_error(str(self.root), self.branch, host=self.host) is not None
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "current remote main" in result["error"]
        spec = ShipExecutor.build_pr_spec(self.ticket, self.host, PrSpecContext(str(self.root), self.branch, {}))
        final_ensure = _ensure_pr._open_pr(self.host, spec, remote="origin", owning_ticket=self.ticket)
        assert "current remote main" in final_ensure["error"]
        ship = ShipExecutor(self.ticket)._open_pr_and_record(self.ticket, self.host, spec)
        assert not ship.ok
        assert "current remote main" in ship.detail
        self.host.create_pr.assert_not_called()

    def test_unreadable_remote_main_holds_both_publication_seams(self) -> None:
        self._commit(self.batch["pages"][0]["path"])
        remote = Path(run_git(self.root, "remote", "get-url", "--push", "origin"))
        remote.rename(remote.with_name("temporarily-unavailable.git"))
        refusal = publication_refusal(self.root, self.branch, host=self.host)
        assert refusal is not None
        assert "current remote main" in refusal
        assert _ensure_pr.refresh_scope_error(str(self.root), self.branch, host=self.host) is not None
        result = _ensure_pr.create_or_defer_pr(str(self.root), self.branch)
        assert "current remote main" in result["error"]
        spec = ShipExecutor.build_pr_spec(self.ticket, self.host, PrSpecContext(str(self.root), self.branch, {}))
        final_ensure = _ensure_pr._open_pr(self.host, spec, remote="origin", owning_ticket=self.ticket)
        assert "current remote main" in final_ensure["error"]
        ship = ShipExecutor(self.ticket)._open_pr_and_record(self.ticket, self.host, spec)
        assert not ship.ok
        assert "current remote main" in ship.detail
        self.host.create_pr.assert_not_called()

    def test_deleted_remote_main_refuses_publication(self) -> None:
        remote = Path(run_git(self.root, "remote", "get-url", "--push", "origin"))
        run_git(remote, "update-ref", "-d", "refs/heads/main")
        refusal = publication_refusal(self.root, self.branch, host=self.host)
        assert refusal is not None
        assert "current remote main is unreadable" in refusal
        self.host.create_pr.assert_not_called()

    def test_remote_read_uses_origin_when_its_fetch_and_push_endpoints_match(self) -> None:
        remote = Path(run_git(self.root, "remote", "get-url", "--push", "origin"))
        run_git(self.root, "remote", "set-url", "origin", str(remote))
        run_git(self.root, "config", "--unset", "remote.origin.pushurl")
        verify_live_main(self.root, self.batch["main_sha"])
        run_git(remote, "update-ref", "-d", "refs/heads/main")
        with pytest.raises(ValueError, match="current remote main is unreadable"):
            verify_live_main(self.root, self.batch["main_sha"])

    def test_a_suffix_matching_branch_cannot_replace_the_actual_main_observation(self) -> None:
        remote = Path(run_git(self.root, "remote", "get-url", "--push", "origin"))
        base = self.batch["main_sha"]
        run_git(remote, "update-ref", "refs/heads/aaa/refs/heads/main", base)
        assert publication_refusal(self.root, self.branch, host=self.host) is None
        tree = run_git(remote, "rev-parse", "main^{tree}")
        replacement = run_git(remote, "commit-tree", tree, "-m", "Unrelated actual main")
        run_git(remote, "update-ref", "refs/heads/main", replacement)
        rows = run_git(self.root, "ls-remote", str(remote), "refs/heads/main").splitlines()
        assert len(rows) == 2
        refusal = publication_refusal(self.root, self.branch, host=self.host)
        assert refusal is not None
        assert "current remote main" in refusal

    def test_unfetched_main_holds_until_its_observed_history_is_readable(self) -> None:
        self._commit(self.batch["pages"][0]["path"])
        remote = Path(run_git(self.root, "remote", "get-url", "--push", "origin"))
        cached = run_git(self.root, "rev-parse", "origin/main")
        tree = run_git(remote, "rev-parse", "main^{tree}")
        successor = run_git(remote, "commit-tree", tree, "-p", cached, "-m", "Later remote source")
        run_git(remote, "update-ref", "refs/heads/main", successor)
        assert run_git(self.root, "rev-parse", "origin/main") == cached
        refusal = publication_refusal(self.root, self.branch, host=self.host)
        assert refusal is not None
        assert "not a readable ancestor of current remote main" in refusal
        self.host.create_pr.assert_not_called()
        run_git(self.root, "fetch", "--no-tags", str(remote), "refs/heads/main")
        assert run_git(self.root, "rev-parse", "origin/main") == cached
        assert publication_refusal(self.root, self.branch, host=self.host) is None
