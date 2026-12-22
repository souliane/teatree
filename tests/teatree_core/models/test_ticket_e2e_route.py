"""Which checkout heads a ticket's e2e run counts at."""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.core.models import Ticket, Worktree
from teatree.core.models.ticket_checkouts import checkout_heads
from teatree.core.models.ticket_e2e_heads import e2e_heads, is_current_head
from teatree.core.overlays.review import ReviewHooks
from tests._overlay_hooks import StubOverlay
from tests.teatree_core.models._shared import _init_repo_with_branch

_GET_OVERLAY = "teatree.core.overlay_loader.get_overlay"


class _ScopedReview(ReviewHooks):
    def mandatory_e2e_repo_slugs(self) -> tuple[str, ...]:
        return ("acme/web",)

    def repo_project_paths(self) -> dict[str, str]:
        return {"web": "acme/web", "api": "acme/api"}


class _ScopedOverlay(_ScopedReview, StubOverlay):
    pass


class _UnscopedOverlay(StubOverlay):
    pass


class TestTheHeadsAnE2eRunCountsAt(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/41", overlay="acme")

    def _checkout(self, repo: str, *, on_disk: bool = True) -> str:
        """Record a worktree of *repo* and return its head ('' when the checkout is not on disk)."""
        repo_dir = self._tmp_path / repo.replace("/", "-")
        if on_disk:
            _init_repo_with_branch(repo_dir, branch="feature", commits_ahead=1)
            (repo_dir / "own.txt").write_text(repo)
            self._git(repo_dir, "add", "own.txt")
            self._git(repo_dir, "commit", "-m", f"change in {repo}")
        Worktree.objects.create(
            ticket=self.ticket, repo_path=repo, branch="feature", extra={"worktree_path": str(repo_dir)}
        )
        return self._git(repo_dir, "rev-parse", "HEAD") if on_disk else ""

    def _git(self, repo_dir: Path, *args: str) -> str:
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        done = subprocess.run(["git", "-C", str(repo_dir), *args], check=True, env=env, capture_output=True, text=True)  # noqa: S607 — test git on PATH
        return done.stdout.strip()

    def test_an_overlay_without_a_scope_keeps_every_checkout_head(self) -> None:
        web, api = self._checkout("acme/web"), self._checkout("acme/api")

        with patch(_GET_OVERLAY, return_value=_UnscopedOverlay()):
            assert e2e_heads(self.ticket) == (web, api) == checkout_heads(self.ticket)

    def test_an_overlay_that_cannot_be_loaded_cannot_select_a_checkout_head(self) -> None:
        self._checkout("acme/web")
        self._checkout("acme/api")

        with patch(_GET_OVERLAY, side_effect=ImproperlyConfigured("no overlay")), pytest.raises(ImproperlyConfigured):
            e2e_heads(self.ticket)

    def test_only_the_checkout_of_a_repo_in_the_scope_counts(self) -> None:
        web, api = self._checkout("acme/web"), self._checkout("acme/api")

        with patch(_GET_OVERLAY, return_value=_ScopedOverlay()):
            assert e2e_heads(self.ticket) == (web,)
            assert is_current_head(self.ticket, web[:12]) is True
            assert is_current_head(self.ticket, f"{web}0") is False
            assert is_current_head(self.ticket, api) is False

    def test_a_checkout_recorded_under_its_bare_repo_name_is_matched_by_its_project_path(self) -> None:
        web, _api = self._checkout("web"), self._checkout("api")

        with patch(_GET_OVERLAY, return_value=_ScopedOverlay()):
            assert e2e_heads(self.ticket) == (web,)

    def test_a_scoped_checkout_that_is_not_on_disk_leaves_no_head_to_count_at(self) -> None:
        self._checkout("acme/web", on_disk=False)
        api = self._checkout("acme/api")

        with patch(_GET_OVERLAY, return_value=_ScopedOverlay()):
            assert e2e_heads(self.ticket) == ()
            assert is_current_head(self.ticket, api) is False

    def test_a_ticket_with_no_checkout_in_the_scope_keeps_every_checkout_head(self) -> None:
        api = self._checkout("acme/api")

        with patch(_GET_OVERLAY, return_value=_ScopedOverlay()):
            assert e2e_heads(self.ticket) == (api,)
