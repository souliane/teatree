"""Shared fixtures for teatree.core test modules."""

import re
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import override_settings

import teatree.utils.git as git_mod
from teatree.backends.gitlab import GitLabCodeHost
from teatree.core.admission_governor import MachineSignal, QuotaSignal
from teatree.core.backend_protocols import DraftState, PrMergeState
from teatree.core.backend_registry import get_backend_provider
from teatree.core.gates.merge_evidence_gate import record_confirmed_forge_merge
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.models import PullRequest, ReviewEvidence, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.critic_verdict import CriticVerdict
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.overlay import OverlayBase, ProvisionStep, RunCommands
from teatree.core.overlay_loader import reset_overlay_cache
from teatree.core.overlays.e2e import E2eHooks
from teatree.core.overlays.review import ReviewHooks
from teatree.core.overlays.runtime import RuntimeHooks
from teatree.core.pr_message import PrMessage
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.task_queues import tasks_setting
from teatree.types import RunCommand
from tests._dispatched_verdicts import dispatched_critic_task, dispatched_review_task
from tests._git_repo import run_git
from tests._mutant_table_kit import feature_branch
from tests.db_alias import RouteAllToAlias, private_databases, unmigrate_core


def seed_merge_safe_verdict(
    *,
    slug: str,
    pr_id: int,
    sha: str,
    reviewer: str = "cold-reviewer",
) -> ReviewVerdict:
    """Record the non-author MERGE_SAFE verdict the merge-verdict gate requires.

    ``execute_bound_merge`` now refuses any merge that lacks a non-stale
    independent ``merge_safe`` :class:`ReviewVerdict` at the live head. The
    production ``t3 <overlay> ticket clear`` path records exactly this verdict
    as a by-product of issuing the CLEAR; tests that build the CLEAR via
    ``MergeClear.issue`` / ``.objects.create`` (bypassing that command) seed it
    here so they still exercise the merge. Seeding is NOT a weakening — it
    reproduces what the real clear path records, with a non-author reviewer.
    """
    return ReviewVerdict.record(
        pr_id=pr_id,
        slug=slug,
        reviewed_sha=sha,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity=reviewer,
        task=dispatched_review_task(slug=slug, pr_id=pr_id, sha=sha),
    )


def record_maker_review_for_test(ticket: Ticket, head_sha: str) -> None:
    """Record the maker proof that precedes review and merge in unrelated tests.

    These fixtures add no regression tests to the production diff they model.
    Gate-specific refusal tests leave this evidence absent or stale themselves.
    """
    ticket.record_anti_vacuity_attestation(
        head_sha,
        "Acceptance criteria checked against the reviewed test fixture diff",
        [],
        no_new_tests=True,
    )


def record_merge_prerequisites_for_test(
    ticket: Ticket | None, head_sha: str, *, slug: str = "", pr_id: int = 0
) -> None:
    """Record maker and critic artifacts on the PR's owning ticket when one resolves."""
    if ticket is None:
        ticket = resolve_gated_ticket(slug=slug, pr_id=pr_id) if slug and pr_id else None
        if ticket is None:
            return
    record_maker_review_for_test(ticket, head_sha)
    CriticVerdict.record_from_envelope(
        ticket=ticket,
        transition="merge",
        head_sha=head_sha,
        task=dispatched_critic_task(ticket, head_sha),
        envelope={
            "grader_identity": "fixture-independent-critic",
            "items": [
                {
                    "slug": slug,
                    "status": "pass",
                    "citation": "Reviewed fixture diff and acceptance criteria",
                }
                for slug in ("test_value", "cleanliness")
            ],
        },
    )


def record_review_context_for_test(ticket: Ticket) -> None:
    """Use the real evidence writer for a completed review of fixture documents."""
    ticket.record_review_context(
        ticket.issue_url or "https://example.test/work-item/1",
        ["https://example.test/specification/1"],
        "Checked the fixture's requirements and referenced document against the diff",
    )


def linked_test_checkout(ticket: Ticket, root: Path) -> Path:
    """A linked worktree checkout of *ticket*'s feature branch, recorded as its checkout row."""
    source = feature_branch(root / "source", {"README.md": "Base\n"}, {"README.md": "Branch\n"})
    checkout = root / "testing"
    run_git(source, "switch", "main")
    run_git(source, "worktree", "add", str(checkout), "feature")
    Worktree.objects.create(
        ticket=ticket, repo_path="sample/project", branch="feature", extra={"worktree_path": str(checkout)}
    )
    return checkout


def run_tests_for_test(checkout: Path, command: list[str] | RunCommand) -> str:
    """`run tests` in *checkout* with *command* as the overlay's test command."""
    with (
        patch("teatree.core.management.commands.run.get_overlay", return_value=CommandOverlay()),
        patch.object(CommandOverlay, "test_command", return_value=command),
    ):
        return call_command("run", "tests", path=str(checkout))


def record_test_run_for_test(ticket: Ticket, root: Path) -> Path:
    """Pass `run tests` in a linked checkout of *ticket*, the evidence a manual testing visit needs."""
    checkout = linked_test_checkout(ticket, root)
    assert run_tests_for_test(checkout, [sys.executable, "-c", "assert True"]) == "Tests completed."
    return checkout


def record_testing_pass_for_test(task: Task) -> TaskAttempt:
    """A testing attempt that records a passing run, the evidence a testing completion needs to advance."""
    return TaskAttempt.objects.create(task=task, exit_code=0, result={"tests_passed": 1})


def record_review_request_prerequisites_for_test(head_sha: str, *, mr_url: str) -> Ticket:
    """Record the maker and independent cold-review evidence, and the clean review bound to the head, before posting."""
    from tests.factories import clean_review_at

    clean_review_at(mr_url, head_sha)
    ticket = Ticket.objects.create(state=Ticket.State.SELF_REVIEWED)
    record_maker_review_for_test(ticket, head_sha)
    ReviewEvidence.record(
        ticket=ticket,
        kind=ReviewEvidence.Kind.COLD_REVIEW,
        reviewer_identity="fixture-independent-reviewer",
        verdict="merge_safe",
        head_sha=head_sha,
    )
    return ticket


def record_confirmed_merge_for_test(ticket: Ticket) -> None:
    """Persist a forge-confirmed SHA with the production merge-evidence recorder.

    The fixture supplies only the external forge observation. The recorder writes
    the ticket's durable evidence and settles its PR row before the FSM advances.
    """
    if not PullRequest.objects.filter(ticket=ticket).exists():
        pr_id = 100_000 + int(ticket.pk)
        PullRequest.objects.create(
            ticket=ticket,
            overlay=ticket.overlay,
            url=f"https://gitlab.com/souliane/teatree/-/merge_requests/{pr_id}",
            repo="souliane/teatree",
            iid=str(pr_id),
        )
    with patch(
        "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state",
        return_value=PrMergeState(state="MERGED", merge_commit_oid="f" * 40),
    ):
        assert record_confirmed_forge_merge(ticket)


def record_owned_pr_for_test(*, slug: str, pr_id: int, head_sha: str) -> Ticket:
    """Give a ticketless CLEAR the PR ledger owner every factory PR has in production."""
    from tests.factories import waive_rubric

    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
    waive_rubric(ticket)
    record_merge_prerequisites_for_test(ticket, head_sha)
    url = f"https://gitlab.com/{slug}/-/merge_requests/{pr_id}"
    PullRequest.objects.create(ticket=ticket, overlay=ticket.overlay, url=url, repo=slug, iid=str(pr_id))
    return ticket


@contextmanager
def ready_review_batch_for_test(mr_url: str, head: str = "a" * 40) -> Generator[None]:
    """Supply a forge listing whose only work-group member has passed CI, at *head*, with a valid text and no notes.

    The batch gate and its readiness checks run unchanged; only the external
    forge observations are scripted for tests of downstream posting behavior.
    """

    class _ReadyHost:
        def current_user(self) -> str:
            return "fixture-owner"

        def list_my_prs(self, *, author: str) -> list[dict[str, object]]:
            assert author == "fixture-owner"
            return [
                {
                    "web_url": mr_url,
                    "title": "Ready fixture MR",
                    "sha": head,
                    "head_pipeline": {"sha": head, "status": "success"},
                }
            ]

        def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
            _ = (slug, pr_id)
            return DraftState.NOT_DRAFT

        def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
            _ = (slug, pr_id)
            return head

        def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
            _ = (repo, pr_iid)
            return []

        def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage:
            _ = (slug, pr_id)
            return PrMessage(title="fix: a ready fixture", body="fix: a ready fixture\n\n## What\nIt.\n\n## Why\nSo.")

    host = _ReadyHost()
    with (
        patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host),
    ):
        yield


pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)


class _CommandReview(ReviewHooks):
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        # Test double with no customer surface — the mandatory-E2E gate
        # is inert here (matches the dogfood overlay's posture).
        _ = changed_files
        return False


class _CommandRuntime(RuntimeHooks):
    def run_commands(self, worktree: Worktree) -> RunCommands:
        return {
            "backend": ["run-backend", worktree.repo_path],
            "frontend": ["run-frontend", worktree.repo_path],
        }

    def pre_run_steps(self, worktree: Worktree, service: str) -> list[ProvisionStep]:
        def remember_pre_run() -> None:
            extra = cast("dict[str, str]", worktree.extra or {})
            extra[f"pre_run_{service}"] = "ran"
            worktree.extra = extra
            worktree.save(update_fields=["extra"])

        return [ProvisionStep(name=f"pre-run-{service}", callable=remember_pre_run)]


class _CommandE2E(E2eHooks):
    def env_extras(self, env_cache: dict[str, str], **_: object) -> dict[str, str]:
        variant = env_cache.get("WT_VARIANT", "")
        return {"E2E_TENANT": variant} if variant else {}


class CommandOverlay(_CommandRuntime, _CommandReview, _CommandE2E, OverlayBase):
    """Minimal overlay for management command tests."""

    def get_repos(self) -> list[str]:
        return ["backend"]

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        def remember_setup() -> None:
            extra = cast("dict[str, str]", worktree.extra or {})
            extra["setup_hook"] = "ran"
            worktree.extra = extra
            worktree.save(update_fields=["extra"])

        return [ProvisionStep(name="remember-setup", callable=remember_setup)]


COMMAND_OVERLAY = "tests.teatree_core.conftest.CommandOverlay"
IMMEDIATE_BACKEND = {"TASKS": tasks_setting(backend="django.tasks.backends.immediate.ImmediateBackend")}
HEALTHY_MACHINE_SIGNAL = MachineSignal(cores=8, load1=0.25, ram_available_gb=20.0)
HEALTHY_QUOTA_SIGNAL = QuotaSignal(
    fresh=True,
    all_accounts_exhausted=False,
    weekly_utilization=0.1,
    short_utilization=0.1,
    seconds_to_weekly_reset=7 * 24 * 3600 * 0.5,
)


@pytest.fixture(autouse=True)
def _clear_overlay_cache() -> Iterator[None]:
    reset_overlay_cache()
    yield
    reset_overlay_cache()


@pytest.fixture(autouse=True)
def _routed_merge_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the merge transport off the host's ``pass`` store: every test stubs the GitLab client anyway."""
    monkeypatch.setattr(
        "teatree.core.merge.ci_rollup.resolve_slug_token",
        lambda *_args, **_kwargs: ForgeTokenResolution(
            "gitlab_token", "t3-teatree", ForgeTokenState.TOKEN, token="routed-test-token"
        ),
    )


OPEN_MR_HEAD = "e" * 40
_MERGE_REQUEST_ENDPOINT = re.compile(r"projects/[^/]+/merge_requests/\d+")


class OpenMergeRequestClient:
    """A ``GitLabAPI`` stand-in: every merge request is open at ``OPEN_MR_HEAD``, any other read yields nothing."""

    def __init__(self) -> None:
        self.get_calls: list[str] = []

    def get_json(self, endpoint: str) -> object:
        self.get_calls.append(endpoint)
        if _MERGE_REQUEST_ENDPOINT.fullmatch(endpoint):
            return {"state": "opened", "sha": OPEN_MR_HEAD}
        return None


@pytest.fixture
def opened_gitlab_forge(monkeypatch: pytest.MonkeyPatch) -> OpenMergeRequestClient:
    """Every GitLab host the merge transport builds reads its merge requests from an open-MR fake, not gitlab.com."""
    client = OpenMergeRequestClient()
    monkeypatch.setattr(get_backend_provider(), "build_gitlab_host", lambda **_: GitLabCodeHost(client=client))
    return client


@pytest.fixture
def running_clone_on_gitlab(monkeypatch: pytest.MonkeyPatch) -> None:
    """The clone a command runs from is hosted on GitLab, whatever repo a test's CLEAR names."""
    monkeypatch.setattr(
        "teatree.core.merge.host_kind._running_clone_origin",
        lambda repo_slug: f"https://gitlab.com/{repo_slug}.git" if repo_slug else "",
    )


@pytest.fixture
def mock_command_overlay() -> Iterator[None]:
    """Patch _discover_overlays to return a CommandOverlay instance."""
    with patch(
        "teatree.core.overlay_loader._discover_overlays",
        return_value={"test": CommandOverlay()},
    ):
        yield


@pytest.fixture
def linked_checkout_on_stubbed_worktree_add(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registration reads the checkout's gitdir and HEAD, which a stubbed ``git`` never writes."""
    worktree_add = git_mod.worktree_add

    def add(repo: str, path: str, branch: str, **options: object) -> bool:
        added = worktree_add(repo, path, branch, **options)
        checkout = Path(path)
        if added and not (checkout / ".git").exists():
            admin = Path(repo) / ".git" / "worktrees" / checkout.name
            admin.mkdir(parents=True, exist_ok=True)
            (admin / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
            checkout.mkdir(parents=True, exist_ok=True)
            (checkout / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
        return added

    monkeypatch.setattr(git_mod, "worktree_add", add)


@dataclass(frozen=True)
class SchemaGuardAlias:
    """Factory for private PostgreSQL databases used by schema_guard tests."""

    register_current: Callable[[], str]
    make_stale: Callable[[], str]


@pytest.fixture
def _unblocked_db(django_db_blocker: pytest.FixtureRequest) -> Iterator[None]:
    """Lift pytest-django's DB-access guard for a test that never touches ``default``."""
    with django_db_blocker.unblock():
        yield


@pytest.fixture
def schema_guard_alias(django_db_setup: None, _unblocked_db: None) -> Iterator[SchemaGuardAlias]:
    """Private, throwaway PostgreSQL databases at head for schema_guard tests, dropped when the test ends.

    The ``RouteAllToAlias`` router stays installed for the alias's whole lifetime: the schema-guard functions under
    test run their own ``migrate --database=<alias>``, whose seed steps would otherwise write to ``default``.
    """
    with ExitStack() as stack:
        new_alias = stack.enter_context(private_databases())

        def _register_current() -> str:
            alias = new_alias()
            stack.enter_context(override_settings(DATABASE_ROUTERS=[RouteAllToAlias(alias)]))
            return alias

        def _make_stale() -> str:
            """A private alias migrated to HEAD, then reverse-migrated ``core`` to ``zero``."""
            alias = _register_current()
            unmigrate_core(alias)
            return alias

        yield SchemaGuardAlias(register_current=_register_current, make_stale=_make_stale)
