"""Definition-of-Done gate: a UI-visible ticket needs a green local, QA or DEV E2E run.

The gate refuses the ``ship()`` transition for a ticket whose change is
visible in the UI (a frontend repo is in scope) when no green E2E artifact on
local, QA or DEV exists, mirroring the existing dirty-worktree preflight. An
explicit recorded override is the escape hatch so the gate can never hard-trap a legitimate
non-UI or exempt ticket.

The pure checks (``is_ui_visible``, ``has_green_e2e_artifact``,
``override_reason``, ``check_local_e2e_dod``) are exercised directly; the
FSM-integration test drives the real ``ship()`` transition and is proven
anti-vacuous by ``test_gate_is_load_bearing_for_ship`` — with the gate
removed, the UI-visible no-E2E ship advances.
"""

import shutil
import subprocess
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.tasks import task_backends
from django.test import TestCase
from django.utils import timezone

from teatree.core.gates import dod_gate
from teatree.core.gates.dod_gate import (
    DodLocalE2EError,
    check_local_e2e_dod,
    has_green_e2e_artifact,
    is_ui_visible,
    override_reason,
)
from teatree.core.intake.e2e_workitem import record_run
from teatree.core.modelkit import gate_registry
from teatree.core.models import PullRequest, Ticket, Worktree
from tests._evidence_note_forge import EvidenceNote, NoteForge, note_forge
from tests._fake_gitlab_merge_request import FakeMergeRequest
from tests._published_e2e_requests import PublishedE2eRequests
from tests.teatree_core.models._shared import _advance_ticket_to_tested, _complete_phase_task, _init_repo_with_branch


def _patch_overlay(frontend_repos: list[str]) -> AbstractContextManager[MagicMock]:
    """Patch the frontend-repo resolution seam ``_frontend_repos`` delegates to."""
    return patch.object(dod_gate, "frontend_repos_for_overlay", return_value=list(frontend_repos))


class TestIsUiVisible(TestCase):
    def test_ticket_with_frontend_repo_in_scope_is_ui_visible(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", repos=["acme-backend", "acme-frontend"])
        with _patch_overlay(["acme-frontend"]):
            assert is_ui_visible(ticket) is True

    def test_backend_only_ticket_is_not_ui_visible(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", repos=["acme-backend"])
        with _patch_overlay(["acme-frontend"]):
            assert is_ui_visible(ticket) is False

    def test_overlay_with_no_frontend_repos_is_never_ui_visible(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", repos=["acme-frontend"])
        with _patch_overlay([]):
            assert is_ui_visible(ticket) is False

    def test_unresolvable_overlay_fails_closed_to_presumed_ui_visible(self) -> None:
        """An unresolvable overlay must FAIL CLOSED — presume UI-visible.

        The safety gate must not be silently skipped on a misconfigured instance.
        """
        from django.core.exceptions import ImproperlyConfigured

        ticket = Ticket.objects.create(overlay="missing", repos=["acme-frontend"])
        with patch.object(dod_gate, "frontend_repos_for_overlay", side_effect=ImproperlyConfigured("no overlay")):
            assert is_ui_visible(ticket) is True

    def test_no_scoped_repos_is_not_ui_visible_even_when_overlay_undeterminable(self) -> None:
        """A ticket with no scoped repos cannot be UI-visible, so fail-closed does not apply.

        Nothing in an empty repo set can intersect ``frontend_repos``; the
        fail-closed branch is reserved for the ambiguous "repos exist but
        cannot be classified" case.
        """
        from django.core.exceptions import ImproperlyConfigured

        ticket = Ticket.objects.create(overlay="missing", repos=[])
        with patch.object(dod_gate, "frontend_repos_for_overlay", side_effect=ImproperlyConfigured("no overlay")):
            assert is_ui_visible(ticket) is False


class TestHasLocalE2EArtifact(TestCase):
    def test_green_local_run_satisfies(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/i/1")
        record_run(ticket, result="green", per_repo_shas={"acme-frontend": "sha"}, env="local")
        assert has_green_e2e_artifact(ticket) is True

    def test_green_dev_run_satisfies(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/i/2")
        record_run(ticket, result="green", per_repo_shas={"acme-frontend": "sha"}, env="dev")
        assert has_green_e2e_artifact(ticket) is True

    def test_red_local_run_does_not_satisfy(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/i/3")
        record_run(ticket, result="red", per_repo_shas={"acme-frontend": "sha"}, env="local")
        assert has_green_e2e_artifact(ticket) is False

    def test_run_with_no_env_does_not_satisfy(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/i/4")
        ticket.merge_extra(set_keys={"e2e_recipe": {"repos": [], "last_run": {"result": "green"}}})
        assert has_green_e2e_artifact(ticket) is False

    def test_no_recipe_does_not_satisfy(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/i/5")
        assert has_green_e2e_artifact(ticket) is False

    def test_malformed_non_mapping_last_run_does_not_crash(self) -> None:
        """A non-mapping ``last_run`` (corrupt durable JSON) is no valid artifact, not a raise."""
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/i/6")
        ticket.merge_extra(set_keys={"e2e_recipe": {"repos": [], "last_run": "garbage"}})
        assert has_green_e2e_artifact(ticket) is False

    def test_malformed_list_last_run_does_not_crash(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/i/7")
        ticket.merge_extra(set_keys={"e2e_recipe": {"repos": [], "last_run": ["not", "a", "mapping"]}})
        assert has_green_e2e_artifact(ticket) is False


class TestOverrideReason(TestCase):
    def test_returns_recorded_reason(self) -> None:
        ticket = Ticket.objects.create(overlay="acme")
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": "non-UI config change"}})
        assert override_reason(ticket) == "non-UI config change"

    def test_returns_empty_when_no_override(self) -> None:
        ticket = Ticket.objects.create(overlay="acme")
        assert override_reason(ticket) == ""

    def test_blank_reason_is_treated_as_no_override(self) -> None:
        ticket = Ticket.objects.create(overlay="acme")
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": "   "}})
        assert override_reason(ticket) == ""


class TestCheckLocalE2EDod(TestCase):
    def test_passes_when_not_ui_visible(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", repos=["acme-backend"])
        with _patch_overlay(["acme-frontend"]):
            check_local_e2e_dod(ticket)  # no raise

    def test_blocks_ui_visible_without_local_e2e(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", repos=["acme-frontend"])
        with _patch_overlay(["acme-frontend"]), pytest.raises(DodLocalE2EError) as exc:
            check_local_e2e_dod(ticket)
        assert "no green E2E artifact" in str(exc.value)
        assert "dod-override" in str(exc.value)  # message names the escape hatch

    def test_passes_ui_visible_with_green_local_e2e(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://example.com/i/10",
            repos=["acme-frontend"],
        )
        record_run(ticket, result="green", per_repo_shas={"acme-frontend": "sha"}, env="local")
        with _patch_overlay(["acme-frontend"]):
            check_local_e2e_dod(ticket)  # no raise

    def test_passes_ui_visible_with_green_dev_e2e(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://example.com/i/11",
            repos=["acme-frontend"],
        )
        record_run(ticket, result="green", per_repo_shas={"acme-frontend": "sha"}, env="dev")
        with _patch_overlay(["acme-frontend"]):
            check_local_e2e_dod(ticket)  # no raise

    def test_override_unblocks_ui_visible_without_e2e(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", repos=["acme-frontend"])
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": "exempt: backend-only despite repo set"}})
        with _patch_overlay(["acme-frontend"]):
            check_local_e2e_dod(ticket)  # no raise

    def test_blocks_when_overlay_undeterminable_and_no_e2e_or_override(self) -> None:
        """Fail-closed: an undeterminable overlay presumes UI-visible and the gate fires."""
        from django.core.exceptions import ImproperlyConfigured

        ticket = Ticket.objects.create(overlay="missing", repos=["acme-frontend"])
        with (
            patch.object(dod_gate, "frontend_repos_for_overlay", side_effect=ImproperlyConfigured("no overlay")),
            pytest.raises(DodLocalE2EError),
        ):
            check_local_e2e_dod(ticket)

    def test_undeterminable_overlay_is_not_a_lockout_with_override(self) -> None:
        """Never-lockout: the override escape hatch still passes under fail-closed."""
        from django.core.exceptions import ImproperlyConfigured

        ticket = Ticket.objects.create(overlay="missing", repos=["acme-frontend"])
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": "exempt config-only change"}})
        with patch.object(dod_gate, "frontend_repos_for_overlay", side_effect=ImproperlyConfigured("no overlay")):
            check_local_e2e_dod(ticket)  # no raise

    def test_undeterminable_overlay_is_not_a_lockout_with_green_e2e(self) -> None:
        """Never-lockout: a green local E2E still passes under fail-closed."""
        from django.core.exceptions import ImproperlyConfigured

        ticket = Ticket.objects.create(overlay="missing", issue_url="https://example.com/i/12", repos=["acme-frontend"])
        record_run(ticket, result="green", per_repo_shas={"acme-frontend": "sha"}, env="local")
        with patch.object(dod_gate, "frontend_repos_for_overlay", side_effect=ImproperlyConfigured("no overlay")):
            check_local_e2e_dod(ticket)  # no raise


class TestShipTransitionDodGate(TestCase):
    """The real FSM ``ship()`` path enforces the gate."""

    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _reviewed_ui_ticket(self) -> Worktree:
        ticket = Ticket.objects.create()
        repo_dir = self._tmp_path / f"repo-{ticket.pk}"
        branch = f"feature-{ticket.pk}"
        _init_repo_with_branch(repo_dir, branch=branch, commits_ahead=1)
        wt = Worktree.objects.create(
            ticket=ticket,
            repo_path=str(repo_dir),
            branch=branch,
            extra={"worktree_path": str(repo_dir)},
        )
        # _advance_ticket_to_tested scopes repos=["backend", "frontend"].
        _advance_ticket_to_tested(ticket)
        _complete_phase_task(ticket, "reviewing")
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        return wt

    def _shipped(self, ticket: Ticket) -> None:
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=False):
            ticket.ship()
            ticket.save()

    def test_ship_opens_the_mr_without_e2e_and_the_review_request_waits_for_it(self) -> None:
        ticket = self._reviewed_ui_ticket().ticket
        self._shipped(ticket)

        with _patch_overlay(["frontend"]), pytest.raises(DodLocalE2EError) as exc:
            ticket.request_review()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED
        assert "no green E2E artifact" in str(exc.value)

    def test_the_review_request_proceeds_with_green_local_e2e(self) -> None:
        ticket = self._reviewed_ui_ticket().ticket
        record_run(ticket, result="green", per_repo_shas={"frontend": "sha"}, env="local")
        self._shipped(ticket)
        with _patch_overlay(["frontend"]):
            ticket.request_review()
            ticket.save()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_the_review_request_proceeds_for_backend_only_ticket(self) -> None:
        ticket = self._reviewed_ui_ticket().ticket
        with _patch_overlay(["some-other-frontend"]), self.captureOnCommitCallbacks(execute=False):
            # The ticket's repos (backend, frontend) do not intersect the
            # overlay's frontend repos here, so it is not UI-visible.
            ticket.ship()
            ticket.request_review()
            ticket.save()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_the_review_request_proceeds_with_recorded_override(self) -> None:
        ticket = self._reviewed_ui_ticket().ticket
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": "exempt feature-flag-gated rollout"}})
        self._shipped(ticket)
        with _patch_overlay(["frontend"]):
            ticket.request_review()
            ticket.save()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_completing_the_ship_stops_at_the_opened_mr_without_e2e(self) -> None:
        ticket = self._reviewed_ui_ticket().ticket
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=False):
            ticket.complete_ship_after_pr_open()
            ticket.save()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED

    def test_gate_is_load_bearing_for_the_review_request(self) -> None:
        """Anti-vacuity: with the gate neutralised, the refused review request advances."""
        ticket = self._reviewed_ui_ticket().ticket
        self._shipped(ticket)
        neutralised = {**gate_registry._REGISTRY, ("gate", "e2e_before_review"): lambda _ticket: None}
        with _patch_overlay(["frontend"]), patch.object(gate_registry, "_REGISTRY", neutralised):
            ticket.request_review()
            ticket.save()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_the_review_request_reads_the_registered_local_e2e_dod_gate(self) -> None:
        """An overlay that registers its own ``local_e2e_dod`` decides the review request through it."""
        ticket = self._reviewed_ui_ticket().ticket
        self._shipped(ticket)
        overridden = {**gate_registry._REGISTRY, ("gate", "local_e2e_dod"): lambda _ticket: None}
        with _patch_overlay(["frontend"]), patch.object(gate_registry, "_REGISTRY", overridden):
            ticket.request_review()
            ticket.save()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED


class TestShipAcceptsTheRunASlotRecords(TestCase):
    """A slot cannot run ``e2e run <work-item>``; its ``record-e2e-run`` at the checkout head is the artifact."""

    _MR = "https://gitlab.com/acme/frontend/-/merge_requests/7"
    _NOTE = f"{_MR}#note_42"

    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _reviewed_ui_ticket(self) -> tuple[Ticket, Path]:
        ticket = Ticket.objects.create()
        repo_dir = self._tmp_path / f"repo-{ticket.pk}"
        branch = f"feature-{ticket.pk}"
        _init_repo_with_branch(repo_dir, branch=branch, commits_ahead=1)
        Worktree.objects.create(
            ticket=ticket, repo_path=str(repo_dir), branch=branch, extra={"worktree_path": str(repo_dir)}
        )
        _advance_ticket_to_tested(ticket)
        _complete_phase_task(ticket, "reviewing")
        PullRequest.objects.create(
            ticket=ticket,
            url=self._MR,
            repo="acme/frontend",
            iid="7",
            state=PullRequest.State.REVIEW_REQUESTED,
            review_requested_at=timezone.now(),
        )
        forge = PublishedE2eRequests()
        forge.publish(
            FakeMergeRequest(
                self._MR, head=_head(repo_dir), source_branch=branch, diffs=[{"new_path": "src/page.component.ts"}]
            )
        )
        self.enterContext(forge.serving())
        ticket.refresh_from_db()
        return ticket, repo_dir

    def _record(self, ticket: Ticket, *flags: str, spec: str = "e2e/widget.spec.ts") -> None:
        """Record a run whose linked note is ours and names the recorded head."""
        note = EvidenceNote(42, head_sha=flags[flags.index("--head-sha") + 1]).raw()
        with note_forge(NoteForge(pr_notes=[note])):
            call_command("lifecycle", "record-e2e-run", str(ticket.pk), "--spec", spec, *flags)

    def _ship(self, ticket: Ticket) -> None:
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=False):
            ticket.ship()
            ticket.request_review()
            ticket.save()

    def _refused(self, ticket: Ticket) -> None:
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=False):
            ticket.ship()
            ticket.save()
        with _patch_overlay(["frontend"]), pytest.raises(DodLocalE2EError):
            ticket.request_review()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED

    def test_a_green_run_posted_on_a_note_at_the_checkout_head_ships(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        head = _head(repo_dir)
        self._record(ticket, "--result", "green", "--head-sha", head, "--posted-url", self._NOTE, "--target", "local")

        self._ship(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_the_published_run_landing_on_an_opened_mr_requests_its_review_once(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=False):
            ticket.ship()
            ticket.save()
        posted = ("--result", "green", "--head-sha", _head(repo_dir), "--posted-url", self._NOTE, "--target", "local")

        with _patch_overlay(["frontend"]):
            self._record(ticket, *posted)
            self._record(ticket, *posted)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_the_self_review_note_waits_for_the_published_run_not_the_mr_open(self) -> None:
        queued = task_backends["default"].results
        queued.clear()
        ticket, repo_dir = self._reviewed_ui_ticket()
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=True):
            ticket.complete_ship_after_pr_open()
            ticket.save()

        assert _note_jobs(queued) == []

        posted = ("--result", "green", "--head-sha", _head(repo_dir), "--posted-url", self._NOTE, "--target", "local")
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=True):
            self._record(ticket, *posted)

        assert _note_jobs(queued) == [[ticket.pk]]

    def test_an_unpublished_run_on_an_opened_mr_requests_no_review(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=False):
            ticket.ship()
            ticket.save()

        with _patch_overlay(["frontend"]):
            self._record(ticket, "--result", "green", "--head-sha", _head(repo_dir), "--target", "local")

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED

    def test_a_red_run_at_the_checkout_head_is_refused(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        self._record(
            ticket, "--result", "red", "--head-sha", _head(repo_dir), "--posted-url", self._NOTE, "--target", "local"
        )
        self._refused(ticket)

    def test_a_green_run_that_was_never_posted_is_refused(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        self._record(ticket, "--result", "green", "--head-sha", _head(repo_dir), "--target", "local")
        self._refused(ticket)

    def test_a_green_run_posted_as_a_bare_merge_request_link_is_refused(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        bare = "https://gitlab.com/acme/frontend/-/merge_requests/7"
        self._record(
            ticket, "--result", "green", "--head-sha", _head(repo_dir), "--posted-url", bare, "--target", "local"
        )
        self._refused(ticket)

    def test_a_green_run_at_another_sha_is_refused(self) -> None:
        ticket, _repo_dir = self._reviewed_ui_ticket()
        self._record(
            ticket, "--result", "green", "--head-sha", "a" * 40, "--posted-url", self._NOTE, "--target", "local"
        )
        self._refused(ticket)

    def test_a_commit_after_the_run_makes_it_stale(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        self._record(
            ticket, "--result", "green", "--head-sha", _head(repo_dir), "--posted-url", self._NOTE, "--target", "local"
        )
        (repo_dir / "later.txt").write_text("later\n")
        _git(repo_dir, "add", "later.txt")
        _git(repo_dir, "commit", "-m", "later")
        self._refused(ticket)

    def test_a_run_on_the_stack_target_is_refused(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        self._record(
            ticket, "--result", "green", "--head-sha", _head(repo_dir), "--posted-url", self._NOTE, "--target", "stack"
        )
        self._refused(ticket)

    def test_a_run_recorded_without_its_target_is_refused(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        self._record(ticket, "--result", "green", "--head-sha", _head(repo_dir), "--posted-url", self._NOTE)
        self._refused(ticket)

    def test_a_red_run_at_a_checkout_git_can_no_longer_read_refuses_the_review(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        other = self._tmp_path / f"other-{ticket.pk}"
        _init_repo_with_branch(other, branch="other", commits_ahead=1)
        Worktree.objects.create(
            ticket=ticket, repo_path=str(other), branch="other", extra={"worktree_path": str(other)}
        )
        posted = ("--posted-url", self._NOTE, "--target", "local")
        self._record(ticket, "--result", "green", "--head-sha", _head(repo_dir), *posted)
        self._record(ticket, "--result", "red", "--head-sha", _head(other), *posted, spec="e2e/other.spec.ts")
        with _patch_overlay(["frontend"]), self.captureOnCommitCallbacks(execute=False):
            ticket.ship()
            ticket.save()
        shutil.rmtree(other / ".git")

        with _patch_overlay(["frontend"]), pytest.raises(DodLocalE2EError):
            ticket.request_review()

    def test_a_red_run_of_another_spec_at_the_same_head_outweighs_the_green_one(self) -> None:
        ticket, repo_dir = self._reviewed_ui_ticket()
        head = _head(repo_dir)
        posted_at_head = ("--head-sha", head, "--posted-url", self._NOTE, "--target", "local")
        self._record(ticket, "--result", "green", *posted_at_head)
        self._record(ticket, "--result", "red", *posted_at_head, spec="e2e/other.spec.ts")
        self._refused(ticket)


def _note_jobs(results: list) -> list[list[object]]:
    return [result.args for result in results if result.task.name == "publish_self_review_notes"]


def _git(repo_dir: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    done = subprocess.run(["git", "-C", str(repo_dir), *args], check=True, env=env, capture_output=True, text=True)  # noqa: S607 — test git on PATH
    return done.stdout.strip()


def _head(repo_dir: Path) -> str:
    return _git(repo_dir, "rev-parse", "HEAD")
