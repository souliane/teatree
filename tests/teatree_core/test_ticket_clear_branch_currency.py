"""``ticket clear`` refuses a CLEAR only on a real merge conflict.

Branch-currency is **conflict-only**: a ``reviewed_sha`` that merely
trails the target branch still clears (GitHub re-applies its diff onto
the live target at squash-merge time, and the merge-time SHA + live-CI
re-checks still guard correctness). The CLEAR is refused only when the
reviewed SHA both trails the target AND the merge produces conflicts an
automatic squash-merge could not resolve. The pre-flight runs BEFORE
:meth:`MergeClear.issue`. Real ``git init`` under ``tmp_path`` exercises
the actual ``merge-tree`` prediction — no mocks on the git layer.
"""

import subprocess
from io import StringIO
from pathlib import Path
from typing import cast
from unittest import mock

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.management.commands import _clear_branch_currency, _clear_migration_fork
from teatree.core.management.commands._clear_branch_currency import check_clear_branch_currency
from teatree.core.management.commands._clear_preflight import clear_local_refusal
from teatree.core.models import Ticket, Worktree
from teatree.core.overlays.review import ReviewHooks
from tests._overlay_hooks import StubOverlay

pytestmark = pytest.mark.usefixtures("readable_ship_tree", "opened_gitlab_forge", "running_clone_on_gitlab")


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _seed_remote(tmp_path: Path) -> Path:
    """Bare remote with one commit on ``main`` containing ``a.txt``."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(seed, "config", "user.name", "Tester")
    (seed / "a.txt").write_text("base\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-m", "initial")
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(bare))
    return bare


def _advance_remote(tmp_path: Path, bare: Path, *, filename: str, content: str) -> None:
    work = tmp_path / f"advance-{filename}"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(work, "config", "user.name", "Tester")
    (work / filename).write_text(content)
    _git(work, "add", filename)
    _git(work, "commit", "-m", f"remote: add {filename}")
    _git(work, "push", "origin", "main")


def _make_behind_clean_sha(tmp_path: Path) -> tuple[Path, str]:
    """Clone whose ``feature-branch`` SHA trails ``origin/main`` but merges clean.

    The feature touches ``b.txt``; the target advances with ``c.txt`` —
    no overlap, so the merge is conflict-free. Returns ``(clone,
    feature_sha)``.
    """
    bare = _seed_remote(tmp_path)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(bare), str(clone))
    _git(clone, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(clone, "config", "user.name", "Tester")
    _git(clone, "checkout", "-b", "feature-branch")
    (clone / "b.txt").write_text("feature\n")
    _git(clone, "add", "b.txt")
    _git(clone, "commit", "-m", "feature")
    feature_sha = _git(clone, "rev-parse", "HEAD")

    _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")
    _git(clone, "fetch", "origin")
    return clone, feature_sha


def _make_behind_conflicting_sha(tmp_path: Path) -> tuple[Path, str]:
    """Clone whose ``feature-branch`` SHA trails AND conflicts with target.

    Both the feature and the target edit ``a.txt`` — the merge cannot be
    resolved automatically. Returns ``(clone, feature_sha)``.
    """
    bare = _seed_remote(tmp_path)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(bare), str(clone))
    _git(clone, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(clone, "config", "user.name", "Tester")
    _git(clone, "checkout", "-b", "feature-branch")
    (clone / "a.txt").write_text("feature-change\n")
    _git(clone, "add", "a.txt")
    _git(clone, "commit", "-m", "feature: change a.txt")
    feature_sha = _git(clone, "rev-parse", "HEAD")

    # Target edits the same file → conflict.
    work = tmp_path / "advance-overlap"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(work, "config", "user.name", "Tester")
    (work / "a.txt").write_text("remote-change\n")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-m", "remote: change a.txt")
    _git(work, "push", "origin", "main")

    _git(clone, "fetch", "origin")
    return clone, feature_sha


class _SafeReview(ReviewHooks):
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        _ = changed_files
        return False


class _SafeOverlay(_SafeReview, StubOverlay):
    """Non-impacting overlay double — keeps the orthogonal E2E gate inert."""


class TestTicketClearBranchCurrency(TestCase):
    """`ticket clear` refuses a CLEAR only on a real merge conflict."""

    @pytest.fixture(autouse=True)
    def _inject_tmp(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        # The mandatory-E2E gate also runs at `ticket clear`; pin a
        # non-impacting overlay so these branch-currency tests exercise only
        # the currency behaviour they are about.
        monkeypatch.setattr("teatree.core.gates.e2e_mandatory_gate.get_overlay", lambda *_a, **_k: _SafeOverlay())

    def _attach_ticket(self, clone: Path, branch: str) -> Ticket:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(clone),
            branch=branch,
            extra={"worktree_path": str(clone)},
        )
        return ticket

    def test_allows_clear_for_behind_but_mergeable_sha(self) -> None:
        """The core requirement: behind-but-conflict-free SHA clears without rebase."""
        clone, behind_sha = _make_behind_clean_sha(self.tmp_path)
        ticket = self._attach_ticket(clone, "feature-branch")

        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "999",
                "souliane/teatree",
                reviewed_sha=behind_sha,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                ticket_id=int(ticket.pk),
            ),
        )

        assert result.get("issued") is True, f"behind-but-clean CLEAR refused: {result}"

    def test_refuses_clear_for_conflicting_sha(self) -> None:
        clone, conflicting_sha = _make_behind_conflicting_sha(self.tmp_path)
        ticket = self._attach_ticket(clone, "feature-branch")

        err = StringIO()
        with pytest.raises(SystemExit) as exc:
            call_command(
                "ticket",
                "clear",
                "998",
                "souliane/teatree",
                reviewed_sha=conflicting_sha,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                ticket_id=int(ticket.pk),
                stderr=err,
            )

        assert exc.value.code == 1
        error = err.getvalue()
        assert "conflict" in error.lower()
        assert "a.txt" in error

    def test_no_worktree_skips_currency_check(self) -> None:
        """Without a worktree to verify against, the check is skipped (do-not-block)."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        # No Worktree attached.

        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "clear",
                "777",
                "souliane/teatree",
                reviewed_sha="c" * 40,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                ticket_id=int(ticket.pk),
            ),
        )

        # What we PIN here is that the branch-currency check itself did
        # not block on conflict grounds.
        error = str(result.get("error", ""))
        assert "conflict" not in error.lower()


class TestCheckClearBranchCurrencyTargetResolution(TestCase):
    """The CLEAR pre-flight predicts against the SAME target the ship path uses.

    A ticket stacked onto an integration branch names it; a CLEAR gate still comparing against
    ``origin/main`` certifies a SHA nobody is going to merge into ``main``.
    """

    _INTEGRATION = "chore/long-lived-integration"

    def _ticket_with_worktree(self, **extra: object) -> Ticket:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED, extra=dict(extra))
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="/repo",
            branch="feat/x",
            extra={"worktree_path": "/repo"},
        )
        return ticket

    def _observed_target(self, ticket: Ticket) -> str:
        seen: dict[str, str] = {}

        def _fake_probe(repo: str, reviewed_sha: str, target: str) -> None:
            _ = repo, reviewed_sha
            seen["target"] = target

        with (
            mock.patch.object(_clear_branch_currency, "sha_conflicts_with_target", _fake_probe),
            mock.patch("teatree.core.worktree.target_branch.git.remote_slug", return_value="acme/repo"),
        ):
            assert check_clear_branch_currency("a" * 40, ticket, "/repo") is None
        return seen["target"]

    def test_the_ticket_target_is_the_clear_target(self) -> None:
        ticket = self._ticket_with_worktree(target_branch={"acme/repo": self._INTEGRATION})
        assert self._observed_target(ticket) == f"origin/{self._INTEGRATION}"

    def test_both_local_checks_read_the_checkout_the_ship_stood_in(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test",
            state=Ticket.State.REVIEW_REQUESTED,
            extra={"ship_invoking_path": "/ws/feat/web", "ship_invoking_branch": "feat"},
        )
        for repo in ("/ws/feat/api", "/ws/feat/web"):
            Worktree.objects.create(
                ticket=ticket, overlay="test", repo_path=repo, branch="feat", extra={"worktree_path": repo}
            )
        seen: list[str] = []

        def _probe(repo: str, *_args: object) -> None:
            seen.append(repo)

        with (
            mock.patch.object(_clear_branch_currency, "sha_conflicts_with_target", _probe),
            mock.patch.object(_clear_migration_fork, "sha_forks_migration_graph", _probe),
            mock.patch("teatree.core.worktree.target_branch.git.remote_slug", return_value="acme/web"),
        ):
            assert clear_local_refusal("a" * 40, ticket) is None

        assert seen == ["/ws/feat/web", "/ws/feat/web"]

    def test_a_prefixed_explicit_target_is_remote_qualified(self) -> None:
        # Returned bare, the fetch step becomes ``git fetch release`` — it fails,
        # and the probe then fails OPEN with no conflict prediction at all.
        ticket = self._ticket_with_worktree(target_branch={"acme/repo": "release/1.2"})
        assert self._observed_target(ticket) == "origin/release/1.2"
