import os
import subprocess
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.config import UserSettings, worktree_root
from teatree.config.checkout_roots import CheckoutRoots
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.intake.repo_expansion import expand_in_flight, provision_added_repos
from teatree.core.management.commands._workspace.ticket_intake import RawTicketInputs, TicketIntake, build_intake
from teatree.core.models import DeferredQuestion, Task, Ticket, Worktree
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_overlay
from teatree.core.tasks import execute_provision
from teatree.core.worktree.worktree_roots import CheckoutState, probe_checkout
from teatree.loop.scanner_factories import _issue_intake_scanner_for
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import RepoSpec
from tests._followup_forge_kit import SCENE_REPO_SPECS
from tests._ssh_forge import ssh_forge_config

pytestmark = pytest.mark.usefixtures("factory_scene")

_BILLINGAPI_ISSUE = "https://gitlab.com/example-group/tooling/billingapi/-/work_items/59"
_FACTORY_ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/541"
_PRODUCT_ISSUE = "https://gitlab.com/example-group/example-product/-/work_items/12"
_TRACKER_ISSUE = "https://gitlab.com/example-group/tracker/-/issues/29"
_UNKNOWN_REPO_ISSUE = "https://gitlab.com/elsewhere/unknown/-/work_items/1"


def _intake_scanner(name: str, overlay: object, settings: UserSettings | None = None) -> IssueIntakeScanner:
    backend = OverlayBackends(
        name=name,
        hosts=(MagicMock(spec=CodeHostBackend),),
        messaging=None,
        ready_labels=(),
        identities=("alice",),
        overlay=overlay,
    )
    resolved = settings or UserSettings(user_identity_aliases=["alice"])
    with patch("teatree.loop.scanner_factories._effective_settings_for_overlay", return_value=resolved):
        scanner = _issue_intake_scanner_for(backend)
    assert isinstance(scanner, IssueIntakeScanner)
    return scanner


class TestIssueIntakeClaimsFromEveryRepoTheOverlayWorksIn(TestCase):
    def test_another_overlay_keeps_every_repo_it_owns(self) -> None:
        overlay = MagicMock()
        overlay.get_followup_repos.return_value = ["acme/tools"]
        overlay.merge_candidate_repo_slugs.return_value = ["acme/app"]
        assert _intake_scanner("acme", overlay).repo_slugs == ("acme/app", "acme/tools")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _intake(overlay: OverlayBase, issue_url: str, repos: str = "") -> TicketIntake:
    return build_intake(overlay, RawTicketInputs(issue_url, repos, variant="", description="x", take_over=False))


@pytest.mark.parametrize("spec", SCENE_REPO_SPECS, ids=lambda spec: spec.name)
def test_an_issue_filed_in_a_factory_repo_names_no_repository_for_its_ticket(spec: RepoSpec) -> None:
    issue_url = f"https://gitlab.com/{spec.project_path}/-/work_items/1"

    assert _intake(get_overlay(FACTORY_OVERLAY), issue_url).repo_names == []


@pytest.mark.parametrize(
    "issue_url", [f"{_BILLINGAPI_ISSUE}#fix=1", _UNKNOWN_REPO_ISSUE], ids=["billingapi", "no-repo"]
)
def test_an_issue_names_no_repository_whatever_project_it_is_filed_in(issue_url: str) -> None:
    assert _intake(get_overlay(FACTORY_OVERLAY), issue_url).repo_names == []


def test_the_repos_the_caller_names_are_the_ticket_repos() -> None:
    intake = _intake(get_overlay(FACTORY_OVERLAY), _BILLINGAPI_ISSUE, "billingapi,example-factory:feat-x")

    assert intake.repo_names == ["billingapi", "example-factory"]
    assert intake.branches == {"example-factory": "feat-x"}


def test_another_overlay_keeps_the_repo_set_core_resolves() -> None:
    overlay = MagicMock()
    overlay.get_workspace_repos.return_value = ["acme/app"]
    overlay.get_issue_repos.return_value = ["acme/app"]

    assert _intake(overlay, _BILLINGAPI_ISSUE).repo_names == ["acme/app"]


def _plan(**overrides: object) -> dict:
    adequacy = {
        "design": {"content": "the change lives in the factory repository"},
        "integration_seams": {"content": ["src/teatree/core/intake/ticket_repos.py"]},
        "edge_cases": {"none_reason": "one repository, one branch"},
        "test_strategy": {"content": "check out the named repository and nothing else"},
        "acceptance_criteria": {"content": ["only the named repository is checked out"]},
    }
    return {"plan_text": "the plan", "base_sha": "a" * 40, "adequacy": adequacy, **overrides}


class TestWorkspaceTicketChecksOutTheRepositoriesNamedForIt(TestCase):
    def _clone(self, name: str) -> None:
        project = get_overlay(FACTORY_OVERLAY).repo_project_paths()[name]
        origin = self.forge / f"{project}.git"
        origin.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        clone = self.clone_root / name
        clone.parent.mkdir(exist_ok=True)
        address = f"git@gitlab.com:{project}.git"
        served = [arg for key, value in ssh_forge_config(self.forge).items() for arg in ("-c", f"{key}={value}")]
        subprocess.run(["git", "clone", "-q", *served, address, str(clone)], check=True, capture_output=True)
        (clone / "README.md").write_text(f"{name}\n", encoding="utf-8")
        _git(clone, "add", "-A")
        _git(clone, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "init")
        _git(clone, "push", "-q", "origin", "main")
        _git(clone, "remote", "set-head", "origin", "main")

    def setUp(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clone_root = home / "clones"
        self.forge = home / "forge"
        self.forge.mkdir()
        self.enterContext(patch.object(Path, "home", return_value=home))
        roots = CheckoutRoots(durable=(worktree_root(overlay=FACTORY_OVERLAY).resolve(),), disposable=(), harness=())
        self.enterContext(patch("teatree.core.runners.provision_disposal.checkout_roots", return_value=roots))
        env = {
            "HOME": str(home),
            "T3_WORKSPACE_DIR": str(self.clone_root),
            "T3_OVERLAY_NAME": FACTORY_OVERLAY,
            "T3_ORIG_CWD": str(home),
        }
        self.enterContext(patch.dict(os.environ, env))
        self._clone("billingapi")
        self.enterContext(
            patch("teatree.core.management.commands._workspace.ticket_intake._issue_requester_key", return_value="")
        )
        unreachable = str(home / "no-such-remote.git")
        provisioning = get_overlay(FACTORY_OVERLAY)
        self.enterContext(patch.object(provisioning, "repo_clone_url", return_value=unreachable))

    def _checked_out(self, issue_url: str) -> list[str]:
        rows = Worktree.objects.filter(ticket__issue_url=issue_url).order_by("pk")
        return [row.repo_path for row in rows if probe_checkout(Path(row.worktree_path)) is CheckoutState.CHECKOUT]

    def test_the_one_repository_named_is_the_only_one_checked_out(self) -> None:
        refusal = StringIO()
        exit_code = 0
        try:
            call_command("workspace", "ticket", _BILLINGAPI_ISSUE, repos="billingapi", description="x", stderr=refusal)
        except SystemExit as exited:
            exit_code = int(exited.code or 0)

        assert exit_code == 0, refusal.getvalue()
        assert Ticket.objects.get(issue_url=_BILLINGAPI_ISSUE).repos == ["billingapi"]
        assert self._checked_out(_BILLINGAPI_ISSUE) == ["billingapi"]

    def test_a_ticket_filed_in_the_tracker_spanning_two_repositories_checks_out_exactly_those_two(self) -> None:
        self._clone("example-factory")

        call_command("workspace", "ticket", _TRACKER_ISSUE, repos="billingapi,example-factory", description="x")

        assert Ticket.objects.get(issue_url=_TRACKER_ISSUE).repos == ["billingapi", "example-factory"]
        assert self._checked_out(_TRACKER_ISSUE) == ["billingapi", "example-factory"]

    def test_teardown_removes_exactly_the_checkouts_of_the_repositories_named_for_the_ticket(self) -> None:
        self._clone("example-factory")
        call_command("workspace", "ticket", _TRACKER_ISSUE, repos="billingapi", description="x")
        call_command("workspace", "ticket", _BILLINGAPI_ISSUE, repos="billingapi,example-factory", description="y")
        kept = [Path(row.worktree_path) for row in Worktree.objects.filter(ticket__issue_url=_BILLINGAPI_ISSUE)]
        [removed] = [Path(row.worktree_path) for row in Worktree.objects.filter(ticket__issue_url=_TRACKER_ISSUE)]

        with (
            patch("teatree.core.runners.worktree_start.docker_compose_down"),
            patch("teatree.core.cleanup.cleanup.drop_db"),
            patch("teatree.core.forge_pr_probe.probe_open_pr", return_value=PrProbe.none()),
        ):
            call_command("workspace", "teardown", path=str(removed), force=True)

        assert not removed.exists()
        assert not Worktree.objects.filter(ticket__issue_url=_TRACKER_ISSUE).exists()
        assert self._checked_out(_BILLINGAPI_ISSUE) == ["billingapi", "example-factory"]
        assert all(path.is_dir() for path in kept)

    def test_with_no_repository_named_nothing_is_checked_out_until_the_caller_names_one(self) -> None:
        refusal = StringIO()
        with pytest.raises(SystemExit):
            call_command("workspace", "ticket", _BILLINGAPI_ISSUE, description="x", stderr=refusal)
        undecided = (Ticket.objects.get(issue_url=_BILLINGAPI_ISSUE).repos, self._checked_out(_BILLINGAPI_ISSUE))

        call_command("workspace", "ticket", _BILLINGAPI_ISSUE, repos="billingapi", description="x", stderr=StringIO())

        assert undecided == ([], [])
        assert "Pass --repos <repo>" in refusal.getvalue()
        assert Ticket.objects.get(issue_url=_BILLINGAPI_ISSUE).repos == ["billingapi"]
        assert self._checked_out(_BILLINGAPI_ISSUE) == ["billingapi"]

    def test_a_repository_named_later_with_its_reason_is_added_to_the_ticket(self) -> None:
        call_command("workspace", "ticket", _BILLINGAPI_ISSUE, repos="billingapi", description="x", stderr=StringIO())
        call_command(
            "workspace", "ticket", _BILLINGAPI_ISSUE, repos="example-factory", reason="factory side", stderr=StringIO()
        )

        ticket = Ticket.objects.get(issue_url=_BILLINGAPI_ISSUE)
        assert ticket.repos == ["billingapi", "example-factory"]
        assert ticket.extra["repo_expansions"] == [{"repos": ["example-factory"], "reason": "factory side"}]

    def test_the_plan_decides_the_repository_and_the_project_of_the_issue_is_never_checked_out(self) -> None:
        self._clone("example-factory")
        ticket = Ticket.objects.create(
            issue_url=_BILLINGAPI_ISSUE,
            overlay=FACTORY_OVERLAY,
            state=Ticket.State.WORK_STARTED,
            extra={"issue_title": "the factory reads the price"},
        )

        execute_provision.call(ticket.pk)

        assert (self._checked_out(_BILLINGAPI_ISSUE), DeferredQuestion.objects.count()) == ([], 0)
        planning = Task.objects.get(ticket=ticket, phase="planning")
        planning.claim(claimed_by="loop-slot")
        with self.captureOnCommitCallbacks(execute=True):
            attempt = record_result_envelope(planning, _plan(repos=["example-factory"]), phase="planning")

        ticket.refresh_from_db()
        assert attempt.error == ""
        assert ticket.repos == ["example-factory"]
        assert self._checked_out(_BILLINGAPI_ISSUE) == ["example-factory"]
        assert not DeferredQuestion.objects.exists()

    def test_a_repository_added_in_flight_is_checked_out_beside_the_existing_one_on_the_ticket_branch(self) -> None:
        self._clone("example-factory")
        call_command("workspace", "ticket", _BILLINGAPI_ISSUE, repos="billingapi", description="x", stderr=StringIO())
        ticket = Ticket.objects.get(issue_url=_BILLINGAPI_ISSUE)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.TESTED)
        ticket.refresh_from_db()
        existing = Worktree.objects.get(ticket=ticket, repo_path="billingapi")

        with self.captureOnCommitCallbacks(execute=True):
            expand_in_flight(ticket, ["example-factory"], reason="billingapi#65 names it", by="task:41")
        provision_added_repos.call(ticket.pk)

        added = Worktree.objects.get(ticket=ticket, repo_path="example-factory")
        kept = Worktree.objects.get(ticket=ticket, repo_path="billingapi")
        assert (kept.pk, kept.worktree_path) == (existing.pk, existing.worktree_path)
        assert added.branch == existing.branch == ticket.extra["branch"]
        assert Path(added.worktree_path).parent == Path(existing.worktree_path).parent
        assert self._checked_out(_BILLINGAPI_ISSUE) == ["billingapi", "example-factory"]
        assert not DeferredQuestion.objects.exists()

    def test_a_ticket_naming_no_repo_is_refused_and_says_how_to_scope_it(self) -> None:
        refusal = StringIO()
        with pytest.raises(SystemExit) as exited:
            call_command("workspace", "ticket", _UNKNOWN_REPO_ISSUE, description="x", stderr=refusal)

        assert exited.value.code == 1
        assert not Worktree.objects.filter(ticket__issue_url=_UNKNOWN_REPO_ISSUE).exists()
        assert Ticket.objects.get(issue_url=_UNKNOWN_REPO_ISSUE).repos == []
        assert "Pass --repos <repo>" in refusal.getvalue()
