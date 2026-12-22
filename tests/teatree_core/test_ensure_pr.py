"""Tests for the ensure-pr helpers (mirrors ``_ensure_pr``).

Split out of ``test_pr_command`` alongside the ``_ensure_pr`` module
extraction: test files mirror the production module path. The behavioural
``ensure-pr`` command tests (PUSHED_ORPHAN / pre-push-deadlock deferral)
stay in ``test_pr_command`` because they drive ``call_command("pr",
"ensure-pr")`` end to end.
"""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import NoReturn, override
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.authoring_credential import reset_authoring_credential_cache
from teatree.core.backend_protocols import BackendResolutionError, PrOpenState, PullRequestSpec
from teatree.core.identity_wiring import AuthoringIdentity
from teatree.core.management.commands import _ensure_pr as ensure_pr_mod
from teatree.core.management.commands._ensure_pr import (
    _ticket_for_branch,
    create_or_defer_pr,
    create_verified_pr,
    defer_unpushed_pr,
)
from teatree.core.management.commands._ensure_pr_result import AUTHOR_UNRESOLVABLE_DEFERRAL
from teatree.core.merge.pr_url_record import record_pr_url
from teatree.core.models import PendingPullRequest, PullRequest, Rubric, RubricCriterion, Ticket, Worktree
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.review.mr_text import TextRequest
from teatree.hooks import _repo_visibility
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError, run_checked
from tests._branch_change import one_commit_branch
from tests._git_repo import make_git_repo, run_git
from tests._issue_read import issue_read
from tests.teatree_core.conftest import CommandOverlay
from tests.teatree_core.pr_command._shared import _MOCK_OVERLAY

pytestmark = pytest.mark.usefixtures("self_reviewed_ship_head")

ORPHAN_BRANCH = "fix/3100-x"
_FORGE_ORIGIN = "git@github.com:souliane/teatree.git"


@contextmanager
def _forge_origin() -> Generator[None]:
    with (
        patch.object(ensure_pr_mod.git, "remote_url", return_value=_FORGE_ORIGIN),
        patch("teatree.core.worktree.branch_owner.remote_url", return_value=_FORGE_ORIGIN),
    ):
        yield


def _raise(error: Exception) -> NoReturn:
    raise error


class TestTicketExtraForBranch(TestCase):
    """Resolve the owning ticket's ``extra`` from the orphan-branch name.

    Lets the pre-push ``ensure-pr`` fallback read the ``more_prs_coming`` flag the rubric derives even
    though it has no ticket handle.
    """

    def setUp(self) -> None:
        remote = patch.object(ensure_pr_mod.git, "remote_url", return_value=_FORGE_ORIGIN)
        remote.start()
        self.addCleanup(remote.stop)

    @staticmethod
    def _opened(branch: str) -> Ticket:
        ticket = _ticket_for_branch(branch)
        assert ticket is not None
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            TextRequest.of(".", branch, ticket, opening=True)
        ticket.refresh_from_db()
        return ticket

    def test_returns_none_when_no_worktree_for_branch(self) -> None:
        assert _ticket_for_branch("no-such-branch") is None

    def test_returns_the_derived_flag_for_a_known_branch(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/873")
        Rubric.populate(ticket, ["The first thing works"])
        checkout = make_git_repo(Path(self.enterContext(TemporaryDirectory())) / "repo")
        run_git(checkout, "remote", "add", "origin", _FORGE_ORIGIN)
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="souliane/teatree",
            branch="fix/873-x",
            extra={"worktree_path": str(checkout)},
        )
        issue = {"state": "open", "body": "## Acceptance\n- The first thing works\n- The second thing works\n"}

        with issue_read(issue):
            assert (self._opened("fix/873-x").extra or {})["more_prs_coming"] is True
        with issue_read({**issue, "body": "## Acceptance\n- The first thing works\n"}):
            assert (self._opened("fix/873-x").extra or {})["more_prs_coming"] is False

    def test_returns_latest_worktree_when_branch_reused(self) -> None:
        old = Ticket.objects.create(
            overlay="test", issue_url="https://x/1", extra={"more_prs_coming": True}, state=Ticket.State.MERGED
        )
        new = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/2", extra={})
        Worktree.objects.create(ticket=old, overlay="test", repo_path="souliane/teatree", branch="shared")
        Worktree.objects.create(ticket=new, overlay="test", repo_path="souliane/teatree", branch="shared")
        assert _ticket_for_branch("shared") == new
        with issue_read({"body": "", "state": "open"}):
            assert self._opened("shared").extra == {"more_prs_coming": False, "more_prs_coming_derived": False}

    def test_another_repos_row_on_the_branch_owns_nothing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/3", extra={"more_prs_coming": True})
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/other-repo", branch="shared")

        assert _ticket_for_branch("shared") is None

    def test_a_merged_ticket_on_the_branch_owns_nothing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/4", state=Ticket.State.MERGED)
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="souliane/teatree", branch="shared")

        assert _ticket_for_branch("shared") is None

    def test_an_unreadable_checkout_with_a_live_claim_defers_opening_the_request(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://github.com/souliane/teatree/issues/873",
            extra={"pr_open_hold": {"reason": "the owner's answer"}},
        )
        checkout = make_git_repo(Path(self.enterContext(TemporaryDirectory())) / "repo")
        Worktree.objects.create(
            ticket=ticket,
            repo_path="souliane/teatree",
            branch=ORPHAN_BRANCH,
            extra={"worktree_path": str(checkout)},
        )
        host = MagicMock()
        spec = PullRequestSpec(repo=str(checkout), branch=ORPHAN_BRANCH, title="fix: example", description="Example")

        unresolved = create_verified_pr(host, spec, remote=_FORGE_ORIGIN)
        assert unresolved.get("skipped", "").startswith("the merge request waits for ")
        host.create_pr.assert_not_called()

        run_git(checkout, "remote", "add", "origin", _FORGE_ORIGIN)
        held = create_verified_pr(host, spec, remote=_FORGE_ORIGIN)
        assert "the owner's answer" in held.get("skipped", "")
        host.create_pr.assert_not_called()


def _orphan_repo(tmp_path: Path) -> Path:
    """A pushed-main repo sitting on an orphan branch with one own commit."""
    origin = tmp_path / "origin.git"
    run_checked(["git", "init", "--bare", "-b", "main", str(origin)])
    work = tmp_path / "work"
    run_checked(["git", "init", "-b", "main", str(work)])
    run_checked(["git", "config", "user.email", "agent@users.noreply.github.com"], cwd=work)
    run_checked(["git", "config", "user.name", "agent"], cwd=work)
    run_checked(["git", "remote", "add", "origin", str(origin)], cwd=work)
    (work / "README.md").write_text("seed\n")
    run_checked(["git", "add", "-A"], cwd=work)
    run_checked(["git", "commit", "-m", "seed"], cwd=work)
    run_checked(["git", "push", "-u", "origin", "main"], cwd=work)
    run_checked(["git", "checkout", "-b", ORPHAN_BRANCH], cwd=work)
    (work / "fix.py").write_text("x = 1\n")
    run_checked(["git", "add", "-A"], cwd=work)
    run_checked(["git", "commit", "-m", "fix(core): own commit"], cwd=work)
    return work


class NonAssignableHost:
    """gh with a pull-only PAT: the login resolves but cannot be assigned."""

    forge = "github"

    def __init__(self) -> None:
        self.created_specs: list[PullRequestSpec] = []

    def current_user(self) -> str:
        return "pullonly-bot"

    def is_assignable(self, *, repo: str, login: str) -> bool:
        return False

    def create_pr(self, spec: PullRequestSpec) -> RawAPIDict:
        if spec.assignee:
            raise CommandFailedError(
                ["gh", "pr", "create"],
                1,
                "",
                f"could not assign user: '{spec.assignee}' not found",
            )
        self.created_specs.append(spec)
        return {"web_url": "https://github.com/souliane/teatree/pull/9999"}

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return PrOpenState.OPEN


class TestEnsurePrGenericPrivacyGate(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        self._monkeypatch = monkeypatch

    def test_generated_body_is_refused_before_create(self) -> None:
        repo = _orphan_repo(self._tmp_path)
        host = NonAssignableHost()
        with (
            patch.object(ensure_pr_mod, "code_host_for_repo_from_overlay", return_value=host),
            one_commit_branch(
                ("fix: subject", "Contact person@firm.tld")  # privacy-scan:allow synthetic fixture
            ),
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
        ):
            result = create_or_defer_pr(str(repo), ORPHAN_BRANCH)

        assert "email" in result.get("error", "")
        assert "person@firm.tld" not in result.get("error", "")  # privacy-scan:allow synthetic fixture
        assert host.created_specs == []

    def test_first_push_refuses_generated_body_before_deferring(self) -> None:
        repo = _orphan_repo(self._tmp_path)
        with (
            one_commit_branch(
                ("fix: subject", "Contact person@firm.tld")  # privacy-scan:allow synthetic fixture
            ),
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
        ):
            result = defer_unpushed_pr(str(repo), ORPHAN_BRANCH)

        assert "email" in result.get("error", "")
        assert not PendingPullRequest.objects.filter(branch=ORPHAN_BRANCH).exists()

    def test_first_push_refuses_ticket_url_in_generated_body(self) -> None:
        repo = _orphan_repo(self._tmp_path)
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://gitlab.corp.local/group/repo/issues/5",  # privacy-scan:allow synthetic fixture
        )
        with (
            patch.object(ensure_pr_mod, "_ticket_for_branch", return_value=ticket),
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
        ):
            result = defer_unpushed_pr(str(repo), ORPHAN_BRANCH)

        assert "internal_hostname" in result.get("error", "")
        assert not PendingPullRequest.objects.filter(branch=ORPHAN_BRANCH).exists()

    def test_generated_pr_check_respects_host_qualified_private_remote(self) -> None:
        remote = "git@gitlab.corp.example:group/repo.git"
        spec = PullRequestSpec(
            repo="/tmp/repo",
            branch="fix/test",
            title="fix",
            description="Contact person@firm.tld",  # privacy-scan:allow synthetic fixture
        )
        self._monkeypatch.setattr(
            _repo_visibility,
            "probe_visibility",
            lambda slug: "PRIVATE" if slug.startswith("gitlab.corp.example/") else "PUBLIC",
        )
        host = NonAssignableHost()
        private_result = ensure_pr_mod._open_pr(host, spec, remote=remote, owning_ticket=None)
        public_result = ensure_pr_mod._open_pr(
            host, spec, remote="git@github.com:souliane/teatree.git", owning_ticket=None
        )

        assert private_result.get("url") == "https://github.com/souliane/teatree/pull/9999"
        assert "generic:email" in public_result.get("error", "")
        assert len(host.created_specs) == 1


class TestNonAssignableIdentityRegression3100(TestCase):
    """``pr create`` must succeed when the host-token login is not assignable."""

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path

    def test_create_succeeds_without_assignee(self) -> None:
        host = NonAssignableHost()
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda repo_path: host)
        repo = _orphan_repo(self._tmp_path)

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = create_or_defer_pr(str(repo), ORPHAN_BRANCH)

        assert result.get("url") == "https://github.com/souliane/teatree/pull/9999"
        assert host.created_specs[0].assignee == ""


class _BotAuthoredConfig(OverlayConfig):
    """Every repo is written under a credential that is not the overlay-wide one."""

    def get_gitlab_token(self) -> str:
        return "owner-token"

    def get_gitlab_token_for_remote(self, remote: str) -> str:
        del remote
        return "bot-token"


class _OwnerAuthoredConfig(OverlayConfig):
    """Every repo is written as the owner — core's default, stated explicitly."""

    def get_gitlab_token(self) -> str:
        return "owner-token"


class TestOverlayReviewerPolicyReachesTheOrphanBranchSpec(TestCase):
    """The second spec-build site carries the overlay's standing reviewer policy.

    ``ensure-pr`` opens the PR for a branch pushed without one, so a policy wired
    only through ``ShipExecutor`` would silently skip every orphan-branch MR —
    and, before the scoping landed, would set the owner as reviewer of their own MR
    on every repo the overlay writes under its own credential.
    """

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path

    def _reviewers_on_spec(self, config: OverlayConfig) -> list[str]:
        host = NonAssignableHost()
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda repo_path: host)
        overlay = CommandOverlay()
        overlay.config = config
        overlay.config.pr_auto_reviewers = ["policy-reviewer"]
        repo = _orphan_repo(self._tmp_path)

        with patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": overlay}):
            create_or_defer_pr(str(repo), ORPHAN_BRANCH)

        return host.created_specs[0].reviewers

    def test_spec_carries_the_overlays_configured_reviewers(self) -> None:
        assert self._reviewers_on_spec(_BotAuthoredConfig()) == ["policy-reviewer"]

    def test_an_owner_authored_repo_gets_no_reviewer(self) -> None:
        assert self._reviewers_on_spec(_OwnerAuthoredConfig()) == []


class AssignableHost:
    """A host that opens the PR and confirms it on re-read — the ordinary create."""

    forge = "github"

    URL = "https://github.com/souliane/teatree/pull/4305"

    def current_user(self) -> str:
        return "souliane"

    def is_assignable(self, *, repo: str, login: str) -> bool:
        return True

    def create_pr(self, spec: PullRequestSpec) -> RawAPIDict:
        return {"web_url": self.URL}

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return PrOpenState.OPEN


class TestEnsurePrRecordsTheVerifiedUrl(TestCase):
    """#4305: the PR this hook opens lands on the ticket, so a later refusal reconciles.

    ``ensure-pr`` runs inside the git PRE-push hook, so its PR is already live by
    the time any post-push refusal fires. Unrecorded, that PR was invisible to the
    retry, which then collided with ``already exists``.
    """

    BRANCH = "fix/4305-x"

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path

    def _repo(self) -> Path:
        origin = self._tmp_path / "origin.git"
        run_checked(["git", "init", "--bare", "-b", "main", str(origin)])
        work = self._tmp_path / "work"
        run_checked(["git", "init", "-b", "main", str(work)])
        run_checked(["git", "config", "user.email", "agent@example.com"], cwd=work)
        run_checked(["git", "config", "user.name", "agent"], cwd=work)
        run_checked(["git", "remote", "add", "origin", str(origin)], cwd=work)
        (work / "README.md").write_text("seed\n")
        run_checked(["git", "add", "-A"], cwd=work)
        run_checked(["git", "commit", "-m", "seed"], cwd=work)
        run_checked(["git", "push", "-u", "origin", "main"], cwd=work)
        run_checked(["git", "checkout", "-b", self.BRANCH], cwd=work)
        (work / "fix.py").write_text("x = 1\n")
        run_checked(["git", "add", "-A"], cwd=work)
        run_checked(["git", "commit", "-m", "fix(core): own commit"], cwd=work)
        return work

    def _create(self, repo: Path) -> dict:
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda repo_path: AssignableHost())
        with _forge_origin(), patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            return dict(create_or_defer_pr(str(repo), self.BRANCH))

    def _owning_ticket(self, repo: Path) -> Ticket:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/4305")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=repo.name,
            branch=self.BRANCH,
            extra={"worktree_path": str(repo)},
        )
        return ticket

    def test_verified_url_lands_on_the_owning_ticket(self) -> None:
        repo = self._repo()
        ticket = self._owning_ticket(repo)

        assert self._create(repo).get("url") == AssignableHost.URL

        ticket.refresh_from_db()
        assert ticket.extra["pr_urls"] == [AssignableHost.URL]
        assert ticket.extra["pr_url_by_branch"] == {self.BRANCH: AssignableHost.URL}

    def test_the_arbiter_row_is_written_too(self) -> None:
        # The JSON index is the ticket's own cache; the merge keystone and the board
        # reconcile resolve a PR's owning ticket through the `PullRequest` row.
        repo = self._repo()
        ticket = self._owning_ticket(repo)

        self._create(repo)

        row = PullRequest.objects.get(url=AssignableHost.URL)
        assert row.ticket_id == ticket.pk

    def test_a_genuinely_orphan_branch_records_nothing(self) -> None:
        # No worktree row names this branch, so there is no ticket to record against.
        repo = self._repo()

        assert self._create(repo).get("url") == AssignableHost.URL

        assert not PullRequest.objects.filter(url=AssignableHost.URL).exists()

    def test_a_create_that_returned_no_url_records_nothing(self) -> None:
        # An unverifiable create is the case the error return exists for;
        # recording it would put a phantom PR on the ticket.
        repo = self._repo()
        ticket = self._owning_ticket(repo)
        self._monkeypatch.setattr(AssignableHost, "create_pr", lambda self, spec: {})

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = self._create(repo)

        assert "no PR url" in result["error"]
        ticket.refresh_from_db()
        assert "pr_urls" not in ticket.extra
        assert not PullRequest.objects.exists()

    def test_recording_twice_neither_duplicates_nor_raises(self) -> None:
        # The ship records the same URL after its own create; the two paths converge.
        repo = self._repo()
        ticket = self._owning_ticket(repo)

        self._create(repo)
        record_pr_url(ticket, AssignableHost.URL, self.BRANCH)

        ticket.refresh_from_db()
        assert ticket.extra["pr_urls"] == [AssignableHost.URL]
        assert PullRequest.objects.filter(url=AssignableHost.URL).count() == 1


class _UnreachableBotConfig(OverlayConfig):
    """An overlay that routes one remote to a bot credential this venue cannot read."""

    def get_gitlab_token(self) -> str:
        return "owner-token"

    @override
    def get_gitlab_token_for_remote(self, remote: str) -> str:
        return "" if "bot-authored" in remote else "owner-token"


class TestAnUnresolvableBotCredentialRefusesLoudly(TestCase):
    """A declared non-owner author that does not resolve here must SAY so.

    In a two-identity setup a bot account writes the MR and a person reviews it.
    When that credential does not resolve in this venue,
    ``get_code_host_for_repo`` correctly declines to build a host rather than falling
    back to the owner token, and ``ensure-pr`` reported the generic "no code host
    configured".

    That message names neither the cause nor the fix, so it reads as "no forge here" —
    and the agent's next move is a host ``glab``, which holds the HUMAN token. Four MRs
    were opened that way in one session, one of which had to be closed and re-created.
    The refusal must name the identity and the remedy, so the wrong path is loud.
    """

    BRANCH = "fix/bot-authored"

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path

    def _repo(self, remote: str) -> Path:
        work = self._tmp_path / "work"
        run_checked(["git", "init", "-b", "main", str(work)])
        run_checked(["git", "remote", "add", "origin", remote], cwd=work)
        return work

    def _result(self, *, identity: AuthoringIdentity, remote: str = "git@gitlab.com:group/bot-authored.git") -> dict:
        repo = self._repo(remote)
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda repo_path: None)
        overlay = SimpleNamespace(config=SimpleNamespace())
        self._monkeypatch.setattr(ensure_pr_mod, "get_overlay", lambda *_a, **_k: overlay)
        # Repo-keyed, so the identity comes from every registered overlay's declaration rather
        # than from the ambient overlay's own config. Patched on authoring_credential, not
        # ensure_pr_mod: the no-host refusal now delegates to unresolvable_author_refusal there.
        self._monkeypatch.setattr(
            "teatree.core.authoring_credential.authoring_identity_for_remote",
            lambda _remote, *, fallback: identity,
        )
        return dict(create_or_defer_pr(str(repo), self.BRANCH))

    def test_the_refusal_names_the_identity_not_a_missing_code_host(self) -> None:
        error = self._result(identity=AuthoringIdentity.UNRESOLVABLE).get("error", "")

        assert "no code host configured" not in error
        assert "cannot approve" in error
        assert "secret store" in error

    def test_the_refusal_names_the_remote_it_is_about(self) -> None:
        error = self._result(identity=AuthoringIdentity.UNRESOLVABLE).get("error", "")

        assert "group/bot-authored" in error

    def test_a_declaration_made_by_a_different_overlay_is_named_too(self) -> None:
        """The pre-push hook is pinned to one overlay prefix; the declaration may be another's."""
        remote = "git@gitlab.com:group/bot-authored.git"
        repo = self._repo(remote)
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda repo_path: None)
        self._monkeypatch.setattr(ensure_pr_mod, "get_overlay", lambda *_a, **_k: SimpleNamespace(config=None))
        declaring = MagicMock(spec=OverlayBase)
        declaring.config = _UnreachableBotConfig()
        reset_authoring_credential_cache()
        with patch("teatree.core.authoring_credential.get_all_overlays", return_value={"other": declaring}):
            error = dict(create_or_defer_pr(str(repo), self.BRANCH)).get("error", "")
        reset_authoring_credential_cache()

        assert "cannot approve" in error
        assert "group/bot-authored" in error

    def _create_with_ambient_overlay(self, repo: Path, *overlays: tuple[str, OverlayConfig]) -> tuple[dict, list[str]]:
        """The result and the tokens any MR was opened under; no host built here can reach the network."""
        opened_by: list[str] = []

        class RecordingHost(AssignableHost):
            def __init__(self, *, token: str, base_url: str) -> None:
                self._token = token

            def create_pr(self, spec: PullRequestSpec) -> RawAPIDict:
                opened_by.append(self._token)
                return super().create_pr(spec)

        ambient = CommandOverlay()
        ambient.config = _OwnerAuthoredConfig()
        registered = {"ambient": ambient}
        for name, config in overlays:
            declaring = CommandOverlay()
            declaring.config = config
            registered[name] = declaring
        self._monkeypatch.setenv("T3_OVERLAY_NAME", "ambient")
        reset_authoring_credential_cache()
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=registered),
            patch("teatree.backends.loader.GitLabCodeHost", RecordingHost),
        ):
            result = dict(create_or_defer_pr(str(repo), ORPHAN_BRANCH))
        reset_authoring_credential_cache()
        return result, opened_by

    def _bot_authored_repo(self) -> Path:
        repo = _orphan_repo(self._tmp_path)
        run_checked(["git", "remote", "set-url", "origin", "git@gitlab.com:group/bot-authored.git"], cwd=repo)
        return repo

    def test_an_ambient_overlay_declaring_nothing_opens_no_mr_as_the_owner(self) -> None:
        """The hook is pinned to one overlay prefix, and the owner's token is not a stand-in for the bot's."""
        result, opened_by = self._create_with_ambient_overlay(
            self._bot_authored_repo(), ("declaring", _UnreachableBotConfig())
        )

        assert opened_by == []
        assert "cannot approve" in result["error"]
        assert "group/bot-authored" in result["error"]

    def test_the_refusal_is_owed_so_the_drain_retries_it_where_the_bot_resolves(self) -> None:
        """A refused hook push lands with no MR, and the hook's venue may see no credential the drain's does."""
        repo = self._bot_authored_repo()

        result, _ = self._create_with_ambient_overlay(repo, ("declaring", _UnreachableBotConfig()))

        assert result["owed"] is True
        row = PendingPullRequest.objects.get(branch=ORPHAN_BRANCH)
        assert row.repo_path == str(repo.resolve())
        assert row.reason == AUTHOR_UNRESOLVABLE_DEFERRAL

    def test_a_resolution_failure_with_no_author_cause_owes_nothing(self) -> None:
        repo = _orphan_repo(self._tmp_path)
        run_checked(["git", "remote", "set-url", "origin", "git@gitlab.com:group/bot-authored.git"], cwd=repo)
        self._monkeypatch.setattr(
            ensure_pr_mod,
            "code_host_for_repo_from_overlay",
            lambda _repo_path: _raise(BackendResolutionError("no token")),
        )

        result, _ = self._create_with_ambient_overlay(repo)

        assert result["error"] == "no token"
        assert "owed" not in result
        assert not PendingPullRequest.objects.exists()

    def test_it_owes_nothing_because_no_retry_can_discharge_it(self) -> None:
        """A missing credential is not a transient race — a deferral would retry forever."""
        assert self._result(identity=AuthoringIdentity.UNRESOLVABLE).get("owed") is not True

    def test_an_owner_authored_repo_keeps_the_generic_message(self) -> None:
        """Behaviour preservation: an ordinary repo with no forge is not an identity fault."""
        error = self._result(identity=AuthoringIdentity.OWNER).get("error", "")

        assert error == "no code host configured"

    def test_a_resolvable_distinct_identity_keeps_the_generic_message(self) -> None:
        """DISTINCT means the bot credential DID resolve, so a None host is a different fault."""
        error = self._result(identity=AuthoringIdentity.DISTINCT).get("error", "")

        assert error == "no code host configured"


class IssueReadingHost(AssignableHost):
    def __init__(self, issue: RawAPIDict | Exception) -> None:
        self.issue = issue
        self.issue_reads: list[str] = []
        self.specs: list[PullRequestSpec] = []

    def get_issue(self, issue_url: str) -> RawAPIDict:
        self.issue_reads.append(issue_url)
        if isinstance(self.issue, Exception):
            raise self.issue
        return self.issue

    def create_pr(self, spec: PullRequestSpec) -> RawAPIDict:
        self.specs.append(spec)
        return super().create_pr(spec)


ACCEPTANCE_ISSUE = {
    "body": "## Acceptance\n\n- `t3 publish` rejects a closing keyword\n- CI and the module-health ratchet are green\n"
}


class TestEnsurePrSeedsTheRubricFromTheIssue(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path

    def _create(self, host: IssueReadingHost, *, planned: bool = False) -> dict:
        repo = _orphan_repo(self._tmp_path)
        self.ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/5870")
        if planned:
            PlanArtifact.objects.create(ticket=self.ticket, plan_text="real plan", recorded_by="op")
        Worktree.objects.create(
            ticket=self.ticket,
            overlay="test",
            repo_path=repo.name,
            branch=ORPHAN_BRANCH,
            extra={"worktree_path": str(repo)},
        )
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda repo_path: host)
        with _forge_origin(), patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            return dict(create_or_defer_pr(str(repo), ORPHAN_BRANCH))

    def _criteria(self) -> list[str]:
        rows = RubricCriterion.objects.filter(rubric__ticket=self.ticket).order_by("ordinal")
        return list(rows.values_list("text", flat=True))

    def test_a_planless_ticket_gets_one_typed_criterion_per_bullet(self) -> None:
        host = IssueReadingHost(ACCEPTANCE_ISSUE)

        assert self._create(host).get("url") == AssignableHost.URL

        assert self._criteria() == [
            "[behaviour] `t3 publish` rejects a closing keyword",
            "[process] CI and the module-health ratchet are green",
        ]

    def test_a_ticket_with_a_plan_does_not_re_read_the_issue(self) -> None:
        host = IssueReadingHost(ACCEPTANCE_ISSUE)

        self._create(host, planned=True)

        assert host.issue_reads == []
        assert self._criteria() == []

    def test_an_issue_without_an_acceptance_section_is_reported_in_the_body(self) -> None:
        host = IssueReadingHost({"body": "## Summary\n\n- just a bullet\n"})

        assert self._create(host).get("url") == AssignableHost.URL

        assert self._criteria() == []
        assert "Rubric not seeded: the issue has no Acceptance section." in host.specs[0].description

    def test_an_unreadable_issue_is_reported_never_an_empty_success(self) -> None:
        host = IssueReadingHost(CommandFailedError(["gh", "api"], 1, "", "boom"))

        assert self._create(host).get("url") == AssignableHost.URL

        assert self._criteria() == []
        assert "Rubric not seeded: the issue could not be read." in host.specs[0].description
