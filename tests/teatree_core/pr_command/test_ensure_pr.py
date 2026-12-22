import re
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.backend_protocols import BackendResolutionError, PrOpenState, PullRequestSpec
from teatree.core.gates import debt_delta_gate
from teatree.core.gates.orphan_guard import BranchReport, BranchStatus
from teatree.core.management.commands import _ensure_pr as ensure_pr_mod
from teatree.core.management.commands import pr as pr_command
from teatree.core.management.commands._ensure_pr import (
    create_or_defer_pr,
    defer_unreadable_pr_state,
    skip_for_classified,
)
from teatree.core.management.commands._ensure_pr_result import EMPTY_DELTA_SKIP, PR_UNKNOWN_DEFERRAL
from teatree.core.models import PendingPullRequest, PullRequest, Ticket, Worktree
from teatree.core.overlay_loader import get_overlay
from teatree.quality.guard_rail_ratchet import Rail
from teatree.utils import git
from teatree.utils.default_tip import RemoteTip
from teatree.utils.git_forge import ForgeGit
from tests._branch_change import one_commit_branch
from tests._git_repo import make_git_repo, run_git
from tests.teatree_core.cleanup._shared import _run_git

from ._control_db_down import CONNECTION_REFUSED, control_db_down
from ._shared import _MOCK_OVERLAY


def _work_in_a_checkout_with_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run from a checkout whose ``origin`` is a local repository holding the checkout's base commit."""
    origin, checkout = tmp_path / "origin.git", tmp_path / "checkout"
    _run_git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    _run_git("init", "-q", "-b", "main", str(checkout), cwd=tmp_path)
    _run_git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base", cwd=checkout)
    _run_git("remote", "add", "origin", str(origin), cwd=checkout)
    _run_git("push", "-q", "origin", "main", cwd=checkout)
    monkeypatch.chdir(checkout)


def _record_branch(ticket: Ticket, path: Path, *, slug: str, branch: str) -> None:
    checkout = make_git_repo(path / branch)
    run_git(checkout, "remote", "add", "origin", f"git@gitlab.com:{slug}.git")
    Worktree.objects.create(
        ticket=ticket, overlay=ticket.overlay, repo_path=slug, branch=branch, extra={"worktree_path": str(checkout)}
    )


class TestEnsurePr(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path

    def test_no_op_when_branch_has_open_pr(self) -> None:
        host = MagicMock()
        self._monkeypatch.setattr(pr_command, "code_host_from_overlay", lambda: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-x"),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch="feat-x",
                    status=BranchStatus.OPEN_PR,
                    ahead_count=3,
                    open_pr_url="https://gitlab.com/org/repo/-/merge_requests/42",
                ),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert result["skipped"] == "open PR exists"
        assert "42" in str(result["url"])
        host.create_pr.assert_not_called()

    def test_no_op_when_branch_synced(self) -> None:
        host = MagicMock()
        self._monkeypatch.setattr(pr_command, "code_host_from_overlay", lambda: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-y"),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch="feat-y",
                    status=BranchStatus.SYNCED,
                    ahead_count=0,
                ),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert "synced" in str(result["skipped"])
        host.create_pr.assert_not_called()

    def test_no_op_when_the_branch_could_only_open_an_empty_pull_request(self) -> None:
        """A re-opened PR on already-squash-merged content costs a whole review cycle."""
        host = MagicMock()
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-e"),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch="feat-e",
                    status=BranchStatus.EMPTY_DELTA,
                    ahead_count=2,
                ),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert result["skipped"] == EMPTY_DELTA_SKIP
        host.create_pr.assert_not_called()

    def test_an_empty_delta_discharges_the_obligation_instead_of_renewing_it(self) -> None:
        """No ``owed`` key: the drain retires the row rather than re-attempting forever."""
        report = BranchReport(repo=".", branch="feat-e", status=BranchStatus.EMPTY_DELTA, ahead_count=2)

        answer = skip_for_classified(report, ".", "feat-e")

        assert answer == {"skipped": EMPTY_DELTA_SKIP, "branch": "feat-e"}

    def test_defers_when_branch_not_on_remote(self) -> None:
        host = MagicMock()
        self._monkeypatch.setattr(pr_command, "code_host_from_overlay", lambda: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-z"),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch="feat-z",
                    status=BranchStatus.UNPUSHED_ORPHAN,
                    ahead_count=2,
                ),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert "not on remote yet" in str(result["skipped"])
        assert "feat-z" in str(result["hint"])
        host.create_pr.assert_not_called()

    def _created_spec(self, branch: str) -> PullRequestSpec:
        host = MagicMock()
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        # ``web_url`` is the canonical cross-host key
        # (GitLab API native).
        host.create_pr.return_value = {"web_url": "https://gitlab.com/souliane/teatree/-/merge_requests/999"}
        host.current_user.return_value = "souliane"
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value=branch),
            patch.object(ensure_pr_mod.git, "remote_url", return_value="git@gitlab.com:souliane/teatree.git"),
            one_commit_branch(("feat: cool thing", "body")),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch=branch,
                    status=BranchStatus.PUSHED_ORPHAN,
                    ahead_count=5,
                ),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert result["url"] == "https://gitlab.com/souliane/teatree/-/merge_requests/999"
        assert result["branch"] == branch
        (spec,) = host.create_pr.call_args.args
        return spec

    def test_creates_pr_when_pushed_orphan(self) -> None:
        spec = self._created_spec("feat-q")
        assert spec.draft is False
        assert spec.branch == "feat-q"
        assert spec.repo == "."
        assert spec.title == "feat: cool thing"

    def test_docs_refresh_without_a_registered_batch_cannot_create(self) -> None:
        host = MagicMock()
        with patch.object(ensure_pr_mod, "code_host_for_repo_from_overlay", return_value=host):
            result = create_or_defer_pr(".", "docs-refresh/batch")
        assert "Documentation refresh held" in result["error"]
        host.create_pr.assert_not_called()

    def test_create_url_failing_reread_is_reported_as_error_not_a_url(self) -> None:
        host = MagicMock()
        host.create_pr.return_value = {"web_url": "https://gitlab.com/souliane/teatree/-/merge_requests/phantom"}
        host.current_user.return_value = "souliane"
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-q"),
            patch.object(ensure_pr_mod.git, "remote_url", return_value="git@gitlab.com:souliane/teatree.git"),
            one_commit_branch(("feat: cool thing", "body")),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch="feat-q",
                    status=BranchStatus.PUSHED_ORPHAN,
                    ahead_count=5,
                ),
            ),
        ):
            for state in (PrOpenState.UNKNOWN, PrOpenState.CLOSED, PrOpenState.MERGED):
                with self.subTest(state=state):
                    host.get_pr_open_state.return_value = state
                    result = cast("dict[str, object]", call_command("pr", "ensure-pr"))
                    assert "url" not in result
                    assert "verify-by-re-read" in str(result["error"])
                    if state is not PrOpenState.UNKNOWN:
                        assert state.value in str(result["error"])

    def test_defers_when_remote_ref_stale_in_pre_push_race(self) -> None:
        """Ensure-pr must defer (not raise) on the pre-push stale-remote race.

        ensure-pr runs in the PRE-push hook. The remote branch ref exists at
        an older base (classify_branch => PUSHED_ORPHAN), but THIS push has
        not landed yet, so the forge rejects PR creation with "No commits
        between main and <branch>". Hard-failing aborts the very push that
        would make the PR creatable — a permanent deadlock. ensure-pr must
        DEFER (skip + exit 0) so the push proceeds and the post-push
        ensure-pr opens the PR.
        """
        from teatree.utils.run import CommandFailedError

        host = MagicMock()
        host.current_user.return_value = "souliane"
        host.create_pr.side_effect = CommandFailedError(
            cmd=["gh", "pr", "create"],
            returncode=1,
            stdout="",
            stderr="pull request create failed: GraphQL: No commits between main and feat-q (createPullRequest)",
        )
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-q"),
            patch.object(ensure_pr_mod.git, "remote_url", return_value="git@gitlab.com:souliane/teatree.git"),
            one_commit_branch(("feat: cool thing", "body")),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch="feat-q",
                    status=BranchStatus.PUSHED_ORPHAN,
                    ahead_count=3,
                ),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        # Deferred, not raised: the push must be allowed to proceed.
        assert "pre-push race" in str(result["skipped"])
        assert "feat-q" in str(result["hint"])
        host.create_pr.assert_called_once()

    def test_defers_and_owes_when_the_open_pr_probe_could_not_answer(self) -> None:
        """A can't-tell probe never becomes a create attempt.

        Creating on an unreadable probe is what refused the SECOND push to a
        branch whose PR already existed: the create answered ``already
        exists`` and the hook aborted the push. The push proceeds instead, and
        the PR stays owed as a durable obligation the drain settles.
        """
        host = MagicMock()
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-u"),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch="feat-u",
                    status=BranchStatus.PR_UNKNOWN,
                    ahead_count=2,
                ),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert result["owed"] is True
        assert "could not be read" in str(result["skipped"])
        host.create_pr.assert_not_called()

    def test_unreadable_pr_state_maps_to_a_deferral_that_owes_the_pr(self) -> None:
        """The classification→answer mapping itself, at the seam the command calls."""
        report = BranchReport(repo=".", branch="feat-v", status=BranchStatus.PR_UNKNOWN, ahead_count=1)

        answer = skip_for_classified(report, ".", "feat-v")

        assert answer == defer_unreadable_pr_state(".", "feat-v")
        assert answer is not None
        assert answer["skipped"] == PR_UNKNOWN_DEFERRAL
        assert answer["owed"] is True

    def test_repo_flag_with_forge_slug_rejected_before_touching_classification(self) -> None:
        """A forge slug given as ``--repo`` fails loud.

        ``owner/repo`` is no filesystem path: the refusal is clear and actionable, and the run must never
        reach branch classification,
        the path that used to silently misreport the branch as SYNCED.
        """
        with patch.object(pr_command, "classify_branch") as mock_classify:
            result = cast(
                "dict[str, object]",
                call_command("pr", "ensure-pr", repo="owner/repo", branch="feature"),
            )

        assert "error" in result
        assert "owner/repo" in str(result["error"])
        assert "pr ensure-remote-pr --project <group/project> --branch <branch> --title <title>" in str(result["hint"])
        mock_classify.assert_not_called()

    def test_a_default_cwd_that_is_no_checkout_is_named_not_read_as_a_branch_verdict(self) -> None:
        # Through the containerized ``t3`` the process cwd is the image WORKDIR, never a checkout.
        not_a_checkout = Path(self._tmp_path)
        self._monkeypatch.chdir(not_a_checkout)

        result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert "skipped" not in result, result
        assert "is not a git checkout" in str(result["error"])
        assert "--repo" in str(result["error"])

    def _classified_branch(self, head: str) -> str:
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value=head),
            patch.object(pr_command, "classify_branch") as classify,
        ):
            classify.side_effect = lambda repo, branch: BranchReport(
                repo=repo, branch=branch, status=BranchStatus.SYNCED, ahead_count=0
            )
            call_command("pr", "ensure-pr")
        return classify.call_args.args[1]

    def test_a_detached_push_classifies_the_branch_the_hook_names(self) -> None:
        self._monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/feat")

        assert self._classified_branch("HEAD") == "feat"

    def test_an_attached_push_classifies_the_checked_out_branch(self) -> None:
        self._monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/other")

        assert self._classified_branch("feat") == "feat"

    def test_classify_branch_git_failure_surfaces_as_structured_error(self) -> None:
        """A git failure during classification is a structured error, never an exception or a silent SYNCED skip."""
        host = MagicMock()
        self._monkeypatch.setattr(pr_command, "code_host_from_overlay", lambda: host)

        from teatree.utils.run import CommandFailedError

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-r"),
            patch.object(
                pr_command,
                "classify_branch",
                side_effect=CommandFailedError(
                    cmd=["git", "-C", ".", "log", "feat-r", "--not", "origin/main"],
                    returncode=128,
                    stdout="",
                    stderr="fatal: ambiguous argument 'origin/main': unknown revision",
                ),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert "error" in result
        assert "feat-r" in str(result["error"])
        host.create_pr.assert_not_called()

    def test_other_create_pr_failure_still_raises(self) -> None:
        """A non-race create_pr failure must still surface (no silent swallow)."""
        from teatree.utils.run import CommandFailedError

        host = MagicMock()
        host.current_user.return_value = "souliane"
        host.create_pr.side_effect = CommandFailedError(
            cmd=["gh", "pr", "create"],
            returncode=1,
            stdout="",
            stderr="pull request create failed: GraphQL: API rate limit exceeded",
        )
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-q"),
            patch.object(ensure_pr_mod.git, "remote_url", return_value="git@gitlab.com:souliane/teatree.git"),
            one_commit_branch(("feat: x", "body")),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch="feat-q",
                    status=BranchStatus.PUSHED_ORPHAN,
                    ahead_count=3,
                ),
            ),
            pytest.raises(CommandFailedError, match="rate limit"),
        ):
            call_command("pr", "ensure-pr")

    def test_refuses_when_ticket_is_at_its_open_pr_budget(self) -> None:
        """The orphan path refuses before creating when at budget."""
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        _record_branch(ticket, self._tmp_path, slug="souliane/teatree", branch="feat-q")
        PullRequest.objects.create(
            ticket=ticket,
            url="https://gitlab.com/souliane/teatree/-/merge_requests/1",
            repo="souliane/teatree",
            iid="1",
            overlay="test",
        )
        host = MagicMock()
        host.current_user.return_value = "souliane"
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-q"),
            patch.object(ensure_pr_mod.git, "remote_url", return_value="git@gitlab.com:souliane/teatree.git"),
            one_commit_branch(("feat: x", "body")),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(repo=".", branch="feat-q", status=BranchStatus.PUSHED_ORPHAN, ahead_count=3),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert "PR budget spent" in str(result["error"])
        assert "souliane/teatree/-/merge_requests/1" in str(result["error"])
        host.create_pr.assert_not_called()

    def test_refuses_when_branch_introduces_net_new_debt(self) -> None:
        """The orphan path refuses before creating on unwaived debt."""
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        _record_branch(ticket, self._tmp_path, slug="souliane/teatree", branch="feat-d")
        host = MagicMock()
        host.current_user.return_value = "souliane"
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)
        new_noqa = (
            "diff --git a/src/teatree/m.py b/src/teatree/m.py\n"
            "--- a/src/teatree/m.py\n+++ b/src/teatree/m.py\n@@ -1,1 +1,2 @@\n"
            " keep = 1\n+risky = frobnicate()  # noqa: F821\n"
        )
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-d"),
            patch.object(ensure_pr_mod.git, "remote_url", return_value="git@gitlab.com:souliane/teatree.git"),
            one_commit_branch(("feat: x", "body")),
            patch.object(debt_delta_gate.git, "branch_diff", return_value=new_noqa),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(repo=".", branch="feat-d", status=BranchStatus.PUSHED_ORPHAN, ahead_count=1),
            ),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert "debt_delta_gate" in str(result["error"])
        host.create_pr.assert_not_called()


class TestAnOrphanBranchIsHeldToTheGuardRailRatchet(TestCase):
    """A branch no ticket owns has no debt waivers to read, but the ratchet has nothing to do with tickets."""

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        _work_in_a_checkout_with_origin(tmp_path, monkeypatch)

    def _ensure(self, inventories: tuple[dict, dict]) -> tuple[dict[str, object], MagicMock]:
        host = MagicMock()
        host.current_user.return_value = "souliane"
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-orphan"),
            patch.object(ensure_pr_mod.git, "remote_url", return_value="git@gitlab.com:souliane/teatree.git"),
            one_commit_branch(("feat: x", "body")),
            patch.object(debt_delta_gate.git, "branch_diff", return_value=""),
            patch("teatree.core.gates.guard_rail_ratchet_gate._inventories", return_value=inventories),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".", branch="feat-orphan", status=BranchStatus.PUSHED_ORPHAN, ahead_count=1
                ),
            ),
        ):
            return cast("dict[str, object]", call_command("pr", "ensure-pr")), host

    def test_a_branch_that_drops_a_refusal_row_is_refused_before_the_pull_request_is_created(self) -> None:
        assert not Ticket.objects.exists()

        result, host = self._ensure(({"refusal:kill-switch": Rail(1)}, {}))

        assert "refusal:kill-switch" in str(result["error"])
        assert "guard rail" in str(result["error"])
        host.create_pr.assert_not_called()

    def test_a_branch_that_only_adds_guard_rails_is_created(self) -> None:
        host_calls = self._ensure(({}, {"refusal:new": Rail(1)}))[1]

        host_calls.create_pr.assert_called_once()


class _RealGitOrphanBranch(TestCase):
    """Real git under ``tmp_path`` for the orphan-branch create path.

    ``origin/main`` carries an unrelated, already-merged commit ``M``; the
    feature branch carries its own work ``B``, and the working tree is left on
    the default branch at ``M``. Only the forge is faked: its listing of ``M`` and ``create_pr``.
    """

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path

    @staticmethod
    def _set_identity(clone: Path) -> None:
        """Give the tmp clone a commit identity (the Docker CI image has none)."""
        _run_git("config", "user.email", "t@t", cwd=clone)
        _run_git("config", "user.name", "t", cwd=clone)

    def _origin_and_feature(self, branch_commits: list[str], *, default_branch: str = "main") -> Path:
        origin = self._tmp_path / "origin.git"
        _run_git("init", "-q", "--bare", "-b", default_branch, str(origin), cwd=self._tmp_path)
        clone = self._tmp_path / "clone"
        _run_git("clone", "-q", str(origin), str(clone), cwd=self._tmp_path)
        self._set_identity(clone)
        _run_git("commit", "--allow-empty", "-q", "-m", "feat(lifecycle): unrelated already-merged (#1426)", cwd=clone)
        # M (the unrelated, already-merged head) IS origin/<default>. The
        # branch is built on a side ref and the working tree is then returned
        # to the default branch at M — the main-clone / wrong-ref condition
        # where HEAD-based sourcing wrongly picks M.
        _run_git("push", "-q", "origin", default_branch, cwd=clone)
        # Point ``origin`` at the GitLab slug so the spec carries the real
        # repo; the bare-origin push above already populated origin/<default>.
        _run_git("remote", "set-url", "origin", "git@gitlab.com:souliane/teatree.git", cwd=clone)
        _run_git("checkout", "-q", "-b", "1534-fix-the-real-work", cwd=clone)
        for subject in branch_commits:
            _run_git("commit", "--allow-empty", "-q", "-m", subject, cwd=clone)
        _run_git("checkout", "-q", default_branch, cwd=clone)
        listed = RemoteTip(git.run(repo=str(clone), args=["rev-parse", default_branch]), held=True)
        self._monkeypatch.setattr(ForgeGit, "branch_tip", lambda _forge, _branch: listed)
        return clone

    def _host(self) -> MagicMock:
        host = MagicMock()
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        host.create_pr.return_value = {"web_url": "https://gitlab.com/souliane/teatree/-/merge_requests/1"}
        host.current_user.return_value = "souliane"
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)
        return host


class TestCreatePrTitleSourcing(_RealGitOrphanBranch):
    """#1534: the PR title/body must come from the branch's OWN commit.

    The former ``HEAD``-based sourcing would title the PR after the unrelated
    already-merged ``M`` (the main-clone / wrong-ref / slug condition #1534
    describes). The opened PR must be titled after ``B``.
    """

    def test_title_derives_from_branch_commit_not_default_head(self) -> None:
        clone = self._origin_and_feature(["fix(y): the real work"])
        host = self._host()

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = create_or_defer_pr(str(clone), "1534-fix-the-real-work")

        assert result["url"] == "https://gitlab.com/souliane/teatree/-/merge_requests/1"
        (spec,) = host.create_pr.call_args.args
        assert spec.title == "fix(y): the real work"
        assert "1426" not in spec.title
        assert "1426" not in spec.description

    def test_oldest_unique_commit_is_the_title_for_multi_commit_branch(self) -> None:
        clone = self._origin_and_feature(["fix(y): the real work", "fix(y): a second commit", "fix(y): one more"])
        host = self._host()

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            create_or_defer_pr(str(clone), "1534-fix-the-real-work")

        (spec,) = host.create_pr.call_args.args
        assert spec.title == "fix(y): the real work"

    def test_no_unique_commit_falls_back_to_wip_not_default_head(self) -> None:
        """Guard: a branch with no commits over origin/<default> must NOT title after M."""
        origin = self._tmp_path / "origin.git"
        _run_git("init", "-q", "--bare", "-b", "main", str(origin), cwd=self._tmp_path)
        clone = self._tmp_path / "clone"
        _run_git("clone", "-q", str(origin), str(clone), cwd=self._tmp_path)
        self._set_identity(clone)
        _run_git("commit", "--allow-empty", "-q", "-m", "feat(lifecycle): unrelated already-merged (#1426)", cwd=clone)
        _run_git("push", "-q", "origin", "main", cwd=clone)
        _run_git("remote", "set-url", "origin", "git@gitlab.com:souliane/teatree.git", cwd=clone)
        # Feature branch sits exactly on origin/main — zero unique commits.
        _run_git("checkout", "-q", "-b", "empty-branch", cwd=clone)
        host = self._host()

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            create_or_defer_pr(str(clone), "empty-branch")

        (spec,) = host.create_pr.call_args.args
        assert spec.title == "WIP: empty-branch"
        assert "1426" not in spec.title


class TestAutoCreatedPrBodySatisfiesDescriptionGate(_RealGitOrphanBranch):
    """The no-orphan hook's own PR body must pass the repo's PR-description gate.

    The hook filled the body from the commit message alone, which carries no
    ``## What`` / ``## Why`` header — so every PR it opened was born failing the
    very ``validate_pr`` the repo enforces on every other PR, and had to be
    patched by hand afterwards.
    """

    def _created_spec(self) -> object:
        clone = self._origin_and_feature(["fix(y): the real work"])
        host = self._host()
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            create_or_defer_pr(str(clone), "1534-fix-the-real-work")
        (spec,) = host.create_pr.call_args.args
        return spec

    def test_generated_body_passes_the_description_gate(self) -> None:
        spec = cast("PullRequestSpec", self._created_spec())

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            validation = get_overlay().validate_pr(spec.title, spec.description)

        assert validation["errors"] == []

    def test_why_section_states_provenance_instead_of_inventing_a_rationale(self) -> None:
        spec = cast("PullRequestSpec", self._created_spec())

        why = spec.description.split("## Why", 1)[1].strip()
        assert "no-orphan" in why
        assert "No author-written rationale exists" in why

    def test_why_section_issues_no_instruction_nobody_will_follow(self) -> None:
        """An ask-the-author TODO is addressed to the author who did not open this PR."""
        spec = cast("PullRequestSpec", self._created_spec())

        why = spec.description.split("## Why", 1)[1]
        assert "TODO" not in why
        assert "Replace this line" not in why

    def test_why_section_names_the_branch_the_hook_rescued(self) -> None:
        """The branch is a fact the hook has — a body assembled from it beats a placeholder."""
        spec = cast("PullRequestSpec", self._created_spec())

        assert "`1534-fix-the-real-work`" in spec.description.split("## Why", 1)[1]

    def test_what_section_carries_the_branch_commit(self) -> None:
        spec = cast("PullRequestSpec", self._created_spec())

        what = spec.description.split("## What", 1)[1].split("## Why", 1)[0]
        assert "fix(y): the real work" in what

    def test_why_section_tracks_the_branch_owning_ticket_without_closing_it(self) -> None:
        """The branch's ``Worktree`` row names the ticket — a reference, never a closing keyword."""
        issue_url = "https://gitlab.com/souliane/teatree/-/issues/1534"
        ticket = Ticket.objects.create(overlay="test", issue_url=issue_url, state=Ticket.State.REVIEW_REQUESTED)
        Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="1534-fix-the-real-work"
        )

        spec = cast("PullRequestSpec", self._created_spec())

        why = spec.description.split("## Why", 1)[1]
        assert f"Tracks {issue_url}." in why
        assert not re.search(r"\b(closes|fixes|resolves)\b", why, re.IGNORECASE)


class TestEnsurePrResolutionError:
    """A mismatched forge surfaces as a structured error result.

    The central AC: ``create_or_defer_pr`` must return a structured
    ``error`` result — never an unhandled exception — when the repo's
    forge has no configured credentials.
    """

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch

    def test_returns_structured_error_on_resolution_failure(self) -> None:
        def _raise(_repo_path: str) -> object:
            msg = "repo origin resolves to the gitlab forge but no gitlab token"
            raise BackendResolutionError(msg)

        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", _raise)

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = create_or_defer_pr(".", "some-branch")

        assert "error" in result
        assert "gitlab" in result["error"]


class TestEnsurePrRefusesAnUnapprovableAuthor:
    """An MR its own author cannot approve is refused BEFORE it exists.

    The pre-push hook is pinned to one ``t3 <overlay>`` prefix, so an overlay carrying no
    scoped-credential declaration opened every MR under the owner — the one identity the forge
    refuses an approval from. The MR looked normal and the block surfaced days later.
    """

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        _work_in_a_checkout_with_origin(tmp_path, monkeypatch)

    def _create(self, refusal: str) -> tuple[dict[str, object], MagicMock, list[tuple[object, str]]]:
        host = MagicMock()
        asked: list[tuple[object, str]] = []

        def _gate(gate_host: object, remote: str) -> str:
            asked.append((gate_host, remote))
            return refusal

        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo: host)
        self._monkeypatch.setattr(ensure_pr_mod, "unapprovable_author_refusal", _gate)
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            return dict(create_or_defer_pr(".", "some-branch")), host, asked

    def test_the_refusal_becomes_the_result_and_no_mr_is_created(self) -> None:
        result, host, _asked = self._create("would be authored by 'the-owner', who is also the approver")
        assert "the-owner" in str(result["error"])
        host.create_pr.assert_not_called()

    def test_the_gate_is_handed_the_repos_own_origin_remote(self) -> None:
        # A gate handed an empty remote declares nothing and can never fire, so the argument
        # carries the whole guard.
        _result, _host, asked = self._create("refused")
        assert [remote for _host_arg, remote in asked] == [git.remote_url(repo=".")]
        assert asked[0][1]


@pytest.mark.usefixtures("readable_ship_tree")
class TestEnsurePrTargetsTheTicketBranch(TestCase):
    """``ensure-pr`` opens its PR against the branch its owning ticket names, else the forge default."""

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path

    def _created_spec(
        self,
        *,
        repo_slug: str = "souliane/teatree",
        branch: str = "feat-q",
    ) -> PullRequestSpec:
        host = MagicMock()
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        host.create_pr.return_value = {"web_url": f"https://github.com/{repo_slug}/pull/940"}
        host.current_user.return_value = "souliane"
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda _repo_path: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value=branch),
            patch.object(ensure_pr_mod.git, "remote_url", return_value=f"git@gitlab.com:{repo_slug}.git"),
            one_commit_branch(("feat: cool thing", "body")),
            patch.object(debt_delta_gate.git, "branch_diff", return_value=""),
            patch.object(
                pr_command,
                "classify_branch",
                return_value=BranchReport(
                    repo=".",
                    branch=branch,
                    status=BranchStatus.PUSHED_ORPHAN,
                    ahead_count=5,
                ),
            ),
        ):
            call_command("pr", "ensure-pr")
        (spec,) = host.create_pr.call_args.args
        return cast("PullRequestSpec", spec)

    def test_a_ticket_naming_no_target_leaves_the_forge_default_in_charge(self) -> None:
        assert self._created_spec().target_branch == ""

    def test_multi_repo_ticket_uses_the_override_for_the_repo_being_pushed(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://example.com/issues/940",
            extra={
                "target_branch": {
                    "acme/repo-a": "stack-a",
                    "acme/repo-b": "stack-b",
                }
            },
        )
        _record_branch(ticket, self._tmp_path, slug="acme/repo-a", branch="feat-a")
        _record_branch(ticket, self._tmp_path, slug="acme/repo-b", branch="feat-b")

        spec_a = self._created_spec(repo_slug="acme/repo-a", branch="feat-a")
        spec_b = self._created_spec(repo_slug="acme/repo-b", branch="feat-b")

        assert spec_a.target_branch == "stack-a"
        assert spec_b.target_branch == "stack-b"


class TestEnsurePrReadsTheControlDbReachabilityFirst(TestCase):
    """``ensure-pr`` states an unreachable control DB instead of dying on it.

    Every path past the classification needs the ORM — ``create_or_defer_pr``
    resolves the owning ``Worktree``, the PR budget and the forge credentials
    through it — so a process that cannot open the control DB used to reach the
    classification and then die on a raw ``OperationalError``. That escaped every
    classifier and wedged the pre-push hook ``ensure-pr`` runs inside.

    Anti-vacuous by construction: the guard fires only when the control DB refuses the
    connection, so the second test proves an ordinary run still reaches the
    classification and gets the real answer. A guard that always fired would fail it.
    """

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch

    def _open_pr_report(self, branch: str) -> BranchReport:
        return BranchReport(
            repo=".",
            branch=branch,
            status=BranchStatus.OPEN_PR,
            ahead_count=3,
            open_pr_url="https://gitlab.com/org/repo/-/merge_requests/1",
        )

    def test_skips_with_the_reachability_reason_when_the_control_db_refuses_the_connection(self) -> None:
        classify = MagicMock()

        with (
            control_db_down(),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-topology"),
            patch.object(pr_command, "classify_branch", classify),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert CONNECTION_REFUSED in str(result["skipped"])
        assert result["branch"] == "feat-topology"
        # Read BEFORE the classification: it is a statement about where this code runs,
        # not an exception to recover from once the branch has already been classified.
        classify.assert_not_called()

    def test_a_reachable_database_still_gets_the_real_classification(self) -> None:
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-reachable"),
            patch.object(pr_command, "classify_branch", return_value=self._open_pr_report("feat-reachable")),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert result["skipped"] == "open PR exists"

    def test_an_open_pr_is_the_answer_the_guard_must_not_mask(self) -> None:
        """The invariant MR !1 demonstrates: an open PR exists, so ensure-pr is a no-op.

        Pinned separately from the reachable-DB case because the two failures look
        alike from the outside and mean opposite things: masking this answer is what
        would let ``ensure-pr`` try to open a SECOND PR for a branch that already has
        one.
        """
        host = MagicMock()
        self._monkeypatch.setattr(pr_command, "code_host_from_overlay", lambda: host)

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(pr_command.git, "current_branch", return_value="feat-open-pr"),
            patch.object(pr_command, "classify_branch", return_value=self._open_pr_report("feat-open-pr")),
        ):
            result = cast("dict[str, object]", call_command("pr", "ensure-pr"))

        assert "/merge_requests/1" in str(result["url"])
        host.create_pr.assert_not_called()


class TestAnUnreadableProbeNeverCreates(TestCase):
    """An UNKNOWN open-PR probe must not be read as "no PR" by the CREATE path.

    ``find_open_pr_for_branch`` is a tri-state precisely so a fail-closed caller can
    tell "no PR" from "could not look". Collapsing UNKNOWN to absent made the pre-push
    hook open a duplicate MR on a branch that already had one, and GitLab answered 409 —
    so the push failed on every branch whose MR already existed.
    """

    def test_an_unknown_probe_owes_the_pr_instead_of_creating_it(self) -> None:
        # The unreadable probe is carried by the classification itself: `classify_branch`
        # returns PR_UNKNOWN rather than an orphan status, so the mapper never has to
        # re-derive it from a side flag.
        report = BranchReport(repo="org/repo", branch="feature", status=BranchStatus.PR_UNKNOWN, ahead_count=1)

        answered = skip_for_classified(report, "/tmp/repo", "feature")

        assert answered is not None
        # A skip that owes nothing would ship the branch with no PR and no retry: the
        # probe stays unreadable while the forge CLI is missing, so every push skips.
        assert answered.get("owed") is True
        assert answered.get("skipped") == PR_UNKNOWN_DEFERRAL
        assert PendingPullRequest.objects.filter(branch="feature").exists()

    def test_a_genuine_orphan_still_creates(self) -> None:
        report = BranchReport(repo="org/repo", branch="feature", status=BranchStatus.PUSHED_ORPHAN, ahead_count=1)

        assert skip_for_classified(report, "/tmp/repo", "feature") is None


class TestEnsurePrOwesTheUnpushedWorkOfARealBranch(_RealGitOrphanBranch):
    BRANCH = "1534-fix-the-real-work"

    def test_a_branch_with_unpushed_work_owes_the_pr(self) -> None:
        clone = self._origin_and_feature([])
        _run_git("checkout", "-q", self.BRANCH, cwd=clone)
        (clone / "work.py").write_text("value = 1\n", encoding="utf-8")
        _run_git("add", "work.py", cwd=clone)
        _run_git("commit", "-q", "-m", "fix(y): the real work", cwd=clone)
        _run_git("checkout", "-q", "main", cwd=clone)

        result = cast("dict[str, object]", call_command("pr", "ensure-pr", repo=str(clone), branch=self.BRANCH))

        assert result["owed"] is True
        assert PendingPullRequest.objects.filter(branch=self.BRANCH).exists()
