"""``workspace teardown`` must not reclaim a ticket whose PR/MR is still open.

Teardown is TICKET-scoped by design and reclaims every worktree of the resolved
ticket. Its ELIGIBILITY condition is whether the ticket is done, judged against
the forge: a sibling worktree whose branch backs a still-open MR must never be
reclaimed as collateral of a done-looking ticket.

Anti-vacuity coverage, driven through the real ``call_command("workspace",
"teardown", ...)`` against real git repos under a temp dir. Only the two
unstoppable externals are faked: the forge open-MR read (HTTP for GitLab) and the forge
API behind ``get_pr_open_state``.

* ``TestRecordedPullRequestRows`` — the ticket-level view. An OPEN row refuses;
    a MERGED row proceeds; a row the forge reports CLOSED-unmerged proceeds even
    though ``PullRequest.State`` has no CLOSED member to record that with.
* ``TestUnrecordedMrBackingAWorktreeBranch`` — the case itself. With ZERO
    recorded rows the forge is still asked whether the branch under teardown
    backs an open MR, so an MR the model never heard of still refuses. RED
    without the branch leg: a recorded-rows-only gate sees nothing and reclaims.
* ``TestFailsClosed`` — an unreadable forge refuses rather than reading
    "unknown" as "not open".
* ``TestOverride`` — ``--allow-open-prs`` is the escape, and it is NOT
    ``--force`` (which only waives the unpushed-commit guard).
* ``TestNoForgeRemote`` — a repo with a READABLE origin on a non-forge host is
    CLEAR, not inconclusive: no forge, therefore no MR to protect.
* ``TestUnreadableRepo`` — a repo whose remote cannot be read at all (a
    corrupted ``.git``, no ``origin`` configured) is UNKNOWN and refuses,
    never collapsed onto the same CLEAR outcome as a genuine non-forge host.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

import teatree.core.forge_pr_probe as probe_mod
import teatree.core.gates.open_pr_teardown_gate as gate_mod
import teatree.core.management.commands._workspace.forge_pr_state as forge_state_mod
import teatree.core.management.commands.workspace as workspace_mod
from teatree.backends.github import GitHubCodeHost
from teatree.core import backend_factory
from teatree.core.backend_protocols import PrOpenState
from teatree.core.gates.open_pr_teardown_gate import OpenPullRequestTeardownError, check_no_open_prs, open_pr_blockers
from teatree.core.management.commands._workspace.forge_pr_state import read_live_pr_state
from teatree.core.models import KnownIssue, PullRequest, Ticket, Worktree
from teatree.core.runners import RunnerResult
from tests._github_api_fake import TOKEN, FakeGitHub

_SLUG = "acme-org/backend"
_MR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/56"
_OPEN_BRANCH = "24-drop-serialized-rollback"
_DONE_BRANCH = "24-drop-stale-lint-ignores"


_GIT = shutil.which("git") or "git"


def _git(repo: Path, *args: str) -> None:
    subprocess.run([_GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _make_clone(root: Path, *, remote: str) -> Path:
    """A real main clone with one commit, optionally carrying a forge ``origin``."""
    clone = root / "clone"
    clone.mkdir(parents=True)
    _git(clone, "init", "-q", "-b", "master")
    _git(clone, "config", "user.email", "dev@example.com")
    _git(clone, "config", "user.name", "dev")
    (clone / "README.md").write_text("seed\n")
    _git(clone, "add", "README.md")
    _git(clone, "commit", "-qm", "seed")
    if remote:
        _git(clone, "remote", "add", "origin", remote)
    return clone


class _TeardownHarness(TestCase):
    """A ticket with two sibling worktrees — real linked git worktrees of one clone."""

    remote = f"git@gitlab.com:{_SLUG}.git"  # privacy-scan:allow

    def setUp(self) -> None:
        super().setUp()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(forge_state_mod, "get_overlay_for_url", return_value=MagicMock()))
        self.ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://gitlab.com/acme-org/backend/-/work_items/24",
            state=Ticket.State.PR_OPENED,
        )
        self.clone = _make_clone(self.tmp, remote=self.remote)
        self.done_dir = self._add_worktree("backend-lint-debt", _DONE_BRANCH)
        self.open_dir = self._add_worktree("backend-serialized-rollback", _OPEN_BRANCH)
        self.done_wt = self._worktree(self.done_dir, _DONE_BRANCH)
        self.open_wt = self._worktree(self.open_dir, _OPEN_BRANCH)
        self.runner = MagicMock()
        self.runner.run.return_value = RunnerResult(ok=True, detail="torn down")

    def _add_worktree(self, name: str, branch: str) -> Path:
        path = self.tmp / name
        _git(self.clone, "worktree", "add", "-q", "-b", branch, str(path))
        return path

    def _worktree(self, path: Path, branch: str) -> Worktree:
        return Worktree.objects.create(
            overlay="test",
            ticket=self.ticket,
            repo_path=path.name,
            branch=branch,
            extra={"worktree_path": str(path)},
            state=Worktree.State.PROVISIONED,
        )

    def _forge_cli(self, *, open_branches: set[str] | None = None, unreadable: bool = False):
        """Fake the GitLab open-MR read: an open MR for every branch in *open_branches*.

        Patches the HTTP seam, not a subprocess — the GitLab arm shells out to nothing, so it
        cannot depend on a ``glab`` the deploy image never declares yet a bind-mounted
        ``~/.local/bin`` may still supply. *unreadable* is the UNKNOWN arm: a read that could
        not answer, which this fail-closed gate must refuse on.
        """
        opened = open_branches or set()

        def _read(_repo_dir: object, branch: str) -> str | None:
            if unreadable:
                return None
            return _MR_URL if branch in opened else ""

        return patch.object(probe_mod, "_open_pr_url", side_effect=_read)

    def _forge_api(self, state: PrOpenState):
        """Fake the code host behind the injected reader, for the recorded-row leg."""
        host = MagicMock()
        host.get_pr_open_state.return_value = state
        return patch.object(forge_state_mod, "get_code_host_for_url", return_value=host)

    def _teardown(self, *extra_args: str) -> None:
        with patch.object(workspace_mod, "WorktreeTeardownRunner", return_value=self.runner):
            call_command("workspace", "teardown", *extra_args, path=str(self.done_dir))

    def assert_nothing_reclaimed(self) -> None:
        assert self.runner.run.call_count == 0, "the gate must refuse BEFORE any worktree is touched"
        assert Worktree.objects.filter(ticket=self.ticket).count() == 2
        assert Worktree.objects.get(pk=self.open_wt.pk).state == Worktree.State.PROVISIONED

    def assert_all_reclaimed(self) -> None:
        assert self.runner.run.call_count == 2, "both sibling worktrees should tear down"


class TestRecordedPullRequestRows(_TeardownHarness):
    def _record(self, state: str = PullRequest.State.OPEN) -> PullRequest:
        return PullRequest.objects.create(
            ticket=self.ticket,
            overlay="test",
            url=_MR_URL,
            repo="acme-org/backend",
            iid="56",
            state=state,
        )

    def test_refuses_while_a_recorded_mr_is_open_on_the_forge(self) -> None:
        self._record()
        with self._forge_cli(), self._forge_api(PrOpenState.OPEN), pytest.raises(OpenPullRequestTeardownError) as exc:
            self._teardown()
        assert _MR_URL in str(exc.value)
        assert "--allow-open-prs" in str(exc.value)
        self.assert_nothing_reclaimed()

    def test_proceeds_when_the_recorded_mr_is_merged(self) -> None:
        self._record()
        with self._forge_cli(), self._forge_api(PrOpenState.MERGED):
            self._teardown()
        self.assert_all_reclaimed()

    def test_proceeds_when_the_recorded_mr_was_closed_unmerged(self) -> None:
        """``PullRequest.State`` cannot record CLOSED, so the model alone would block forever."""
        self._record()
        with self._forge_cli(), self._forge_api(PrOpenState.CLOSED):
            self._teardown()
        self.assert_all_reclaimed()

    def test_a_merged_row_is_settled_without_a_forge_call(self) -> None:
        self._record(state=PullRequest.State.MERGED)
        with self._forge_cli(), self._forge_api(PrOpenState.OPEN) as host_factory:
            self._teardown()
        assert host_factory.call_count == 0, "MERGED is terminal — no forge read needed"
        self.assert_all_reclaimed()


class TestUnrecordedMrBackingAWorktreeBranch(_TeardownHarness):
    """The case: the open MR was recorded NOWHERE, so only the forge could see it."""

    def test_refuses_when_a_sibling_branch_backs_an_open_mr(self) -> None:
        assert not PullRequest.objects.filter(ticket=self.ticket).exists()
        with self._forge_cli(open_branches={_OPEN_BRANCH}), pytest.raises(OpenPullRequestTeardownError) as exc:
            self._teardown()
        assert _OPEN_BRANCH in str(exc.value)
        assert _MR_URL in str(exc.value)
        self.assert_nothing_reclaimed()

    def test_proceeds_when_no_branch_backs_an_open_mr(self) -> None:
        with self._forge_cli(open_branches=set()):
            self._teardown()
        self.assert_all_reclaimed()


class TestFailsClosed(_TeardownHarness):
    def test_refuses_when_the_branch_probe_fails(self) -> None:
        with self._forge_cli(unreadable=True), pytest.raises(OpenPullRequestTeardownError) as exc:
            self._teardown()
        assert "unknown" in str(exc.value)
        self.assert_nothing_reclaimed()

    def test_refuses_when_the_forge_read_cannot_run_at_all(self) -> None:
        """A backend that cannot even be built is UNKNOWN, never verified absence."""
        with (
            patch.object(probe_mod, "_open_pr_url", side_effect=RuntimeError("backend unavailable")),
            pytest.raises(OpenPullRequestTeardownError),
        ):
            self._teardown()
        self.assert_nothing_reclaimed()
        assert KnownIssue.objects.open().filter(fingerprint=f"forge_pr_unreadable:gitlab.com/{_SLUG}").exists()

    def test_refuses_when_a_recorded_row_reads_unknown(self) -> None:
        PullRequest.objects.create(ticket=self.ticket, overlay="test", url=_MR_URL, repo="acme-org/backend", iid="56")
        with self._forge_cli(), self._forge_api(PrOpenState.UNKNOWN), pytest.raises(OpenPullRequestTeardownError):
            self._teardown()
        self.assert_nothing_reclaimed()


class TestMalformedPullList(_TeardownHarness):
    remote = f"https://github.com/{_SLUG}.git"

    def test_malformed_pages_keep_the_notice_open_and_refuse_teardown(self) -> None:
        fake = FakeGitHub()
        targets = [f"/repos/{_SLUG}/pulls?state=open&head=acme-org:{branch}" for branch in (_DONE_BRANCH, _OPEN_BRANCH)]
        fingerprint = f"forge_pr_unreadable:github.com/{_SLUG}"
        with (
            fake.serving(),
            patch.object(backend_factory, "code_host_for_repo_from_overlay", return_value=GitHubCodeHost(token=TOKEN)),
        ):
            for target in targets:
                fake.answer("GET", target, {"message": "unavailable"}, status=503)
            with pytest.raises(OpenPullRequestTeardownError):
                self._teardown()
            notice = KnownIssue.objects.open().get(fingerprint=fingerprint)

            for malformed in ({"message": "incomplete"}, [{"number": 7}], [{"html_url": ""}]):
                with self.subTest(malformed=malformed):
                    for target in targets:
                        fake.answer(
                            "GET", target, [], headers={"Link": f'<https://api.github.com{target}&page=2>; rel="next"'}
                        )
                        fake.answer("GET", f"{target}&page=2", malformed)
                    with pytest.raises(OpenPullRequestTeardownError):
                        self._teardown()
                    self.assert_nothing_reclaimed()
                    assert KnownIssue.objects.open().get(fingerprint=fingerprint).pk == notice.pk


class TestOverride(_TeardownHarness):
    def test_allow_open_prs_reclaims_despite_an_open_mr(self) -> None:
        with self._forge_cli(open_branches={_OPEN_BRANCH}):
            self._teardown("--allow-open-prs")
        self.assert_all_reclaimed()

    def test_force_alone_does_not_waive_the_open_pr_gate(self) -> None:
        """``--force`` waives the unpushed-commit guard only — it must not disable this gate."""
        with self._forge_cli(open_branches={_OPEN_BRANCH}), pytest.raises(OpenPullRequestTeardownError):
            self._teardown("--force")
        self.assert_nothing_reclaimed()


class TestUnreadableRepo(_TeardownHarness):
    """M4: an unreadable repo must refuse teardown, not read as "no forge, nothing to protect".

    Distinct from ``TestFailsClosed``'s forge-CLI failures: here the *git remote
    read itself* cannot run (a corrupted ``.git``), which used to collapse onto
    :attr:`~teatree.core.forge_pr_probe.PrProbeOutcome.NONE` — the same outcome
    as a genuinely non-forge remote — and let destructive teardown proceed.
    """

    def test_an_unreadable_repo_blocks_teardown(self) -> None:
        link = self.open_dir / ".git"
        gitdir = link.read_bytes()
        link.unlink()
        with patch.object(backend_factory, "code_host_for_repo_from_overlay") as resolve:
            resolve.return_value.fetch_open_pr_url_for_branch.return_value = ""
            with pytest.raises(OpenPullRequestTeardownError) as exc:
                self._teardown()
            assert "unknown" in str(exc.value)
            self.assert_nothing_reclaimed()
            notice = self._checkout_notice()

            link.write_bytes(gitdir)
            self._teardown()
            self.assert_all_reclaimed()
        notice.refresh_from_db()
        assert notice.resolved_at is not None

    def test_a_direct_probe_reports_unreadable_origin_and_clears_after_recovery(self) -> None:
        _git(self.clone, "remote", "remove", "origin")
        with patch.object(backend_factory, "code_host_for_repo_from_overlay") as resolve:
            resolve.return_value = None
            assert probe_mod.probe_open_pr(self.open_dir, _OPEN_BRANCH).is_unknown
            notice = self._checkout_notice()
            _git(self.clone, "remote", "add", "origin", self.remote)
            resolve.return_value = MagicMock()
            resolve.return_value.fetch_open_pr_url_for_branch.return_value = None
            assert probe_mod.probe_open_pr(self.open_dir, _OPEN_BRANCH).is_unknown
            notice.refresh_from_db()
            assert notice.resolved_at is not None
            forge_notice = KnownIssue.objects.open().get(fingerprint=f"forge_pr_unreadable:gitlab.com/{_SLUG}")
            resolve.return_value.fetch_open_pr_url_for_branch.return_value = ""
            assert probe_mod.probe_open_pr(self.open_dir, _OPEN_BRANCH).outcome is probe_mod.PrProbeOutcome.NONE
        forge_notice.refresh_from_db()
        assert forge_notice.resolved_at is not None

    def _checkout_notice(self) -> KnownIssue:
        return KnownIssue.objects.open().get(kind="forge_pr_unreadable", summary__contains=str(self.open_dir.resolve()))


class TestNoForgeRemote(_TeardownHarness):
    # A READABLE origin pointing at a host that is not a forge — distinct
    # from TestUnreadableRepo below, where the remote cannot be read AT ALL. An
    # origin-less repo is no longer exercised here: `git remote get-url origin`
    # fails non-zero with no `origin` configured too, so (per M4) it is now
    # correctly UNKNOWN, not CLEAR — it is indistinguishable from "could not read".
    remote = "git@git.example.org:acme-org/backend.git"  # privacy-scan:allow

    def test_a_repo_with_no_forge_origin_is_clear(self) -> None:
        with patch.object(probe_mod, "_open_pr_url", side_effect=AssertionError("must not probe")):
            self._teardown()
        self.assert_all_reclaimed()


class TestGateHelpersDirect(_TeardownHarness):
    """The gate's public helpers, called directly (not only via the command)."""

    def test_open_pr_blockers_is_empty_for_no_worktrees(self) -> None:
        def _reader(_url: str) -> PrOpenState:
            return pytest.fail("must not read the forge when there is nothing to reclaim")

        assert open_pr_blockers(self.ticket, [], read_pr_state=_reader) == []

    def test_check_no_open_prs_override_skips_the_forge_and_never_raises(self) -> None:
        def _reader(_url: str) -> PrOpenState:
            return pytest.fail("the override must skip every forge read")

        # allow_open_prs short-circuits: no read, no raise.
        check_no_open_prs(self.ticket, [self.open_wt], read_pr_state=_reader, allow_open_prs=True)

    def test_read_live_pr_state_is_unknown_when_no_host_resolves(self) -> None:
        with patch.object(forge_state_mod, "get_code_host_for_url", return_value=None):
            assert read_live_pr_state(_MR_URL) == PrOpenState.UNKNOWN

    def test_read_live_pr_state_returns_the_hosts_reported_state(self) -> None:
        host = MagicMock()
        host.get_pr_open_state.return_value = PrOpenState.MERGED
        with patch.object(forge_state_mod, "get_code_host_for_url", return_value=host):
            assert read_live_pr_state(_MR_URL) == PrOpenState.MERGED
        host.get_pr_open_state.assert_called_once_with(pr_url=_MR_URL)

    def test_live_pr_state_is_unknown_for_a_blank_url(self) -> None:
        def _reader(_url: str) -> PrOpenState:
            return pytest.fail("a blank url must never be read")

        assert gate_mod._live_pr_state("", _reader) == PrOpenState.UNKNOWN

    def test_live_pr_state_fails_closed_when_the_reader_raises(self) -> None:
        def _reader(_url: str) -> PrOpenState:
            msg = "forge down"
            raise RuntimeError(msg)

        assert gate_mod._live_pr_state(_MR_URL, _reader) == PrOpenState.UNKNOWN

    def test_branch_pr_blockers_skips_a_worktree_with_no_dir_on_disk(self) -> None:
        gone = Worktree.objects.create(
            overlay="test",
            ticket=self.ticket,
            repo_path="backend",
            branch="24-vanished",
            extra={"worktree_path": str(self.tmp / "does-not-exist")},
            state=Worktree.State.PROVISIONED,
        )
        assert gate_mod._branch_pr_blockers([gone]) == []

    def test_open_pr_url_for_branch_is_none_for_a_blank_branch(self) -> None:
        assert gate_mod._open_pr_url_for_branch(self.clone, "") is None

    def test_open_pr_url_for_branch_is_unknown_when_the_github_host_cannot_answer(self) -> None:
        remote = subprocess.CompletedProcess(
            args=["git"], returncode=0, stdout="https://github.com/acme/backend", stderr=""
        )
        with (
            patch.object(probe_mod, "run_with_status", return_value=remote),
            patch.object(probe_mod, "_open_pr_url", return_value=None),
        ):
            assert gate_mod._open_pr_url_for_branch(self.clone, "feature") is None
