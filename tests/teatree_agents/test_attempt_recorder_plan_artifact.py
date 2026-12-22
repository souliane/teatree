"""The planning envelope is the producer: agent result -> PlanArtifact + Rubric rows.

Two things are pinned here. The phase-alias regression: a task
stored with the accepted short verb ``"plan"`` recorded no ``PlanArtifact``, so the plan
gate refused ``WORK_STARTED -> PLAN_RECORDED`` and the ticket wedged at ``WORK_STARTED``.


And the functional contract this file exists for: a REAL planning envelope, carrying the
five-section manifest a planner emits, driven through ``record_result_envelope`` produces
BOTH the plan row and the ticket's rubric — the acceptance criteria have one home, and the
plan is what fills it. Nothing here patches a setting; the enforcement has no off switch.
"""

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.result_envelope_shape import validate_result_keys
from teatree.config.repos_row import RowRead
from teatree.core.intake.ticket_checkout import smoke_planning_target
from teatree.core.intake.ticket_repos import record_ticket_repos
from teatree.core.modelkit.task_failure_taxonomy import (
    FailureKind,
    RecoveryStrategy,
    is_environmental,
    recovery_strategy,
)
from teatree.core.models import DeferredQuestion, Rubric, RubricCriterion, Session, Task, Ticket, Worktree
from teatree.core.models.errors import NoPlanArtifactError
from teatree.core.models.plan_adequacy import all_negated_adequacy
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.plan_decision import has_plan_decision
from teatree.core.models.rubric import PHASE_CRITERIA
from teatree.core.models.ticket_start_record import StartSource, approve_start
from teatree.core.provision.failure_question import provision_failure_marker
from teatree.core.question_heal import withdraw_healed
from teatree.core.runners.base import RunnerResult
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._declared_repos import declare, entry
from tests._git_repo import make_git_repo, run_git

_FORTY_HEX = "a" * 40
_CITATION = "unit: tests/teatree_agents/test_attempt_recorder_plan_artifact.py"

_CRITERIA = [
    "a planning envelope produces the ticket's rubric rows",
    "a thin envelope is refused before any row is written",
]


def _full_adequacy() -> dict:
    return {
        "design": {"content": "carry base_sha + adequacy through the result envelope"},
        "integration_seams": {"content": ["src/teatree/agents/result_schema.py"]},
        "edge_cases": {"none_reason": "no edges: the recorder already reads both keys"},
        "test_strategy": {"content": "record a planning envelope and assert both rows"},
        "acceptance_criteria": {"content": list(_CRITERIA)},
    }


def _envelope(**overrides: object) -> dict:
    return {"plan_text": "the plan", "base_sha": _FORTY_HEX, "adequacy": _full_adequacy(), **overrides}


def _planning_task(*, phase: str = "planning") -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, overlay="acme")
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    task = Task.objects.create(ticket=ticket, session=session, phase=phase)
    task.claim(claimed_by="loop-slot")
    return task


class TestPlanArtifactPhaseAlias(TestCase):
    def test_short_verb_plan_records_artifact_and_advances(self) -> None:
        task = _planning_task(phase="plan")
        record_result_envelope(task, _envelope(), phase="plan")
        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert PlanArtifact.objects.filter(ticket=task.ticket).exists()
        assert task.ticket.state == Ticket.State.PLAN_RECORDED
        assert task.status == Task.Status.COMPLETED

    def test_canonical_planning_records_artifact_and_advances(self) -> None:
        task = _planning_task(phase="planning")
        record_result_envelope(task, _envelope(), phase="planning")
        task.ticket.refresh_from_db()
        assert PlanArtifact.objects.filter(ticket=task.ticket).exists()
        assert task.ticket.state == Ticket.State.PLAN_RECORDED

    def test_ticket_is_not_stranded_at_started(self) -> None:
        task = _planning_task(phase="plan")
        record_result_envelope(task, _envelope(), phase="plan")
        task.ticket.refresh_from_db()
        assert task.ticket.state != Ticket.State.WORK_STARTED

    def test_phase_from_task_field_when_envelope_phase_blank(self) -> None:
        task = _planning_task(phase="plan")
        record_result_envelope(task, _envelope())
        assert PlanArtifact.objects.filter(ticket=task.ticket).exists()

    def test_non_planning_phase_records_no_artifact(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="code")
        task = Task.objects.create(ticket=ticket, session=session, phase="code")
        task.claim(claimed_by="loop-slot")
        record_result_envelope(
            task,
            {"plan_text": "ignored", "files_modified": [{"path": "a.py", "action": "modified"}]},
            phase="code",
        )
        assert not PlanArtifact.objects.filter(ticket=ticket).exists()

    def test_empty_plan_text_records_no_artifact(self) -> None:
        task = _planning_task(phase="plan")
        with pytest.raises(NoPlanArtifactError):
            record_result_envelope(task, _envelope(plan_text="   "), phase="plan")
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()


class TestAPlanningEnvelopeProducesTheRubric(TestCase):
    """The functional proof of the collapse: one envelope, both rows, no setting."""

    def test_a_real_planning_envelope_records_the_plan_and_its_rubric(self) -> None:
        task = _planning_task()
        record_result_envelope(task, _envelope(), phase="planning")
        task.refresh_from_db()
        task.ticket.refresh_from_db()

        artifact = PlanArtifact.objects.get(ticket=task.ticket)
        assert artifact.base_sha == _FORTY_HEX
        assert artifact.adequacy == _full_adequacy()

        rubric = Rubric.objects.active_for_ticket(task.ticket)
        assert rubric is not None
        assert set(_CRITERIA) <= {c.text for c in rubric.criteria.all()}

        assert task.ticket.state == Ticket.State.PLAN_RECORDED
        assert task.status == Task.Status.COMPLETED

    def test_the_plans_criteria_are_added_beside_the_seeded_phase_criterion(self) -> None:
        # The phase criterion is seeded AND graded before the plan lands, so a destructive
        # populate cannot be masked by `Task.complete` re-seeding the same text afterwards.
        task = _planning_task()
        task.session.visit_phase("planning")
        seeded = Rubric.objects.active_for_ticket(task.ticket)
        assert seeded is not None
        seeded.criteria.get(ordinal=0).record_grade(
            status="pass", grader_identity="cold-reviewer", reviewed_sha=_FORTY_HEX, rationale=_CITATION
        )

        record_result_envelope(task, _envelope(), phase="planning")

        rubric = Rubric.objects.active_for_ticket(task.ticket)
        assert rubric is not None
        assert {c.text for c in rubric.criteria.all()} == {PHASE_CRITERIA["planning"], *_CRITERIA}
        survived = rubric.criteria.get(text=PHASE_CRITERIA["planning"])
        assert survived.status == RubricCriterion.Status.PASS
        assert survived.grader_identity == "cold-reviewer"

    def test_a_bound_adequate_envelope_passes_key_validation(self) -> None:
        assert validate_result_keys(_envelope()) == ""

    def test_a_thin_envelope_fails_the_attempt_rather_than_the_recorder(self) -> None:
        # A planner refusal is the PLANNER's failure, so it lands as a FAILED attempt the
        # requeue sweep can see — not an exception out of the recorder, which strands the
        # task CLAIMED with no attempt and no diagnostic.
        task = _planning_task()
        attempt = record_result_envelope(task, {"plan_text": "scope: X\nacceptance: Y"}, phase="planning")
        task.refresh_from_db()
        assert "base_sha" in attempt.error
        assert task.status == Task.Status.FAILED
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()
        assert Rubric.objects.active_for_ticket(task.ticket) is None

    def test_an_unfalsifiable_criterion_fails_the_attempt_not_the_recorder(self) -> None:
        adequacy = _full_adequacy()
        adequacy["acceptance_criteria"] = {"content": ["the existing resolver test suite passes UNMODIFIED"]}
        task = _planning_task()
        attempt = record_result_envelope(task, _envelope(adequacy=adequacy), phase="planning")
        task.refresh_from_db()
        assert "INACTION" in attempt.error
        assert task.status == Task.Status.FAILED
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()

    def test_the_planner_envelope_cannot_waive_the_rubric(self) -> None:
        # The all-negatives manifest IS the human-authorized plan-bypass, so a planner
        # emitting it would waive the rubric gate with nobody having authorized anything.
        task = _planning_task()
        envelope = _envelope(adequacy=dict(all_negated_adequacy("nothing to declare")))
        attempt = record_result_envelope(task, envelope, phase="planning")
        task.refresh_from_db()
        assert "plan-bypass" in attempt.error
        assert task.status == Task.Status.FAILED
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()

    def test_an_envelope_declaring_no_criteria_adds_none_of_its_own(self) -> None:
        task = _planning_task()
        adequacy = _full_adequacy()
        adequacy["acceptance_criteria"] = {"none_reason": "docs-only ticket, no behaviour to accept"}
        record_result_envelope(task, _envelope(adequacy=adequacy), phase="planning")
        assert PlanArtifact.objects.filter(ticket=task.ticket).exists()
        rubric = Rubric.objects.active_for_ticket(task.ticket)
        assert rubric is not None
        assert {c.text for c in rubric.criteria.all()} == {PHASE_CRITERIA["planning"]}


class TestAPlannerThatCouldNotReadTheTarget(TestCase):
    def test_the_plan_is_bound_to_the_target_head_its_checkout_fetches(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            origin = make_git_repo(Path(root) / "origin", default_branch="master")
            checkout = Path(root) / "checkout"
            run_git(Path(root), "clone", "-q", str(origin), str(checkout))
            task = _planning_task()
            Worktree.objects.create(
                ticket=task.ticket,
                overlay="acme",
                repo_path="acme/product",
                branch="feature",
                extra={"worktree_path": str(checkout)},
            )
            run_git(origin, "commit", "-q", "--allow-empty", "-m", "lands after the clone")
            attempt = record_result_envelope(task, _envelope(base_sha=None), phase="planning")
            assert attempt.error == ""
            artifact = PlanArtifact.objects.get(ticket=task.ticket)
            assert artifact.base_sha == run_git(origin, "rev-parse", "HEAD")

    def test_with_no_checkout_on_disk_the_plan_is_still_refused(self) -> None:
        task = _planning_task()
        attempt = record_result_envelope(task, _envelope(base_sha=""), phase="planning")
        assert "base_sha" in attempt.error
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()


_TRACKER_ISSUE = "https://github.com/acme/tracker/issues/{}"
_BACKEND_ISSUE = "https://github.com/acme/backend/issues/{}"


class _AcmeReview:
    def repo_project_paths(self) -> dict[str, str]:
        return {"backend": "acme/backend"}


class _Acme(_AcmeReview):
    def get_workspace_repos(self) -> list[str]:
        return ["backend", "acme/frontend"]

    def repo_clone_url(self, repo_name: str) -> str:
        return ""


class TestThePlanNamesTheRepositoriesOfItsTicket(TestCase):
    @pytest.fixture(autouse=True)
    def _workspace(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch

    def setUp(self) -> None:
        self.enterContext(patch("teatree.core.intake.ticket_repos.get_overlay_for_ticket", return_value=_Acme()))

    def _task(self, *, repos: list[str] | None = None, branch: str = "", number: int = 7) -> Task:
        task = _planning_task()
        Ticket.objects.filter(pk=task.ticket_id).update(
            issue_url=_TRACKER_ISSUE.format(number), repos=repos or [], extra={"branch": branch} if branch else {}
        )
        task.ticket.refresh_from_db()
        return task

    def _smoke_task(
        self, *, branch: str = "", target: str = "main", legacy: bool = False, project: str = "acme/backend"
    ) -> Task:
        declare(self.monkeypatch, [entry("backend", project, default_branch=target)], factory_repo="backend")
        task = self._task(repos=[] if legacy else ["backend"], branch=branch)
        task.ticket.overlay = FACTORY_OVERLAY
        task.ticket.issue_url = _BACKEND_ISSUE.format(7)
        task.ticket.save(update_fields=["overlay", "issue_url"])
        approve_start(task.ticket, by="smoke test", source=StartSource.SMOKE_RUN)
        return task

    def _checked_out(self, task: Task, origin: Path) -> Path:
        checkout = self.tmp_path / "checkout"
        run_git(self.tmp_path, "clone", origin.as_uri(), str(checkout))
        Worktree.objects.create(
            ticket=task.ticket,
            overlay=task.ticket.overlay,
            repo_path="backend",
            branch="main",
            extra={"worktree_path": str(checkout)},
        )
        return checkout

    def test_the_repositories_the_plan_names_are_recorded_whatever_project_the_issue_is_filed_in(self) -> None:
        task = self._task()

        with (
            patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner,
            self.captureOnCommitCallbacks(execute=True),
        ):
            provisioner.return_value.run.return_value = RunnerResult(ok=True, detail="provisioned")
            record_result_envelope(task, _envelope(repos=["acme/backend", "acme/frontend"]), phase="planning")

        task.ticket.refresh_from_db()
        assert task.ticket.repos == ["acme/backend", "acme/frontend"]
        assert task.ticket.state == Ticket.State.PLAN_RECORDED

    def test_the_plan_fetch_and_checkout_do_not_hold_the_run_transaction(self) -> None:
        task = self._task(branch="7-fix")
        observations: list[tuple[str, bool]] = []
        savepoints = list(connection.savepoint_ids)

        def fetch(_ticket: Ticket) -> str:
            observations.append(("fetch", PlanArtifact.objects.filter(ticket=task.ticket).exists()))
            assert connection.savepoint_ids == savepoints
            return _FORTY_HEX

        def provision(*_args: object, **_kwargs: object) -> RunnerResult:
            observations.append(("checkout", Task.objects.get(pk=task.pk).status == Task.Status.COMPLETED))
            assert connection.savepoint_ids == savepoints
            return RunnerResult(ok=True, detail="provisioned")

        with (
            patch("teatree.agents.plan_artifact_recorder.planning_target_head", side_effect=fetch),
            patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner,
            self.captureOnCommitCallbacks(execute=True),
        ):
            provisioner.return_value.run.side_effect = provision
            attempt = record_result_envelope(task, _envelope(base_sha="", repos=["acme/backend"]), phase="planning")

        assert attempt.error == ""
        assert observations == [("fetch", False), ("checkout", True)]

    def test_a_plan_naming_no_repository_on_a_ticket_with_none_is_refused_and_records_no_plan(self) -> None:
        task = self._task()

        attempt = record_result_envelope(task, _envelope(), phase="planning")

        task.ticket.refresh_from_db()
        assert "names no repository" in attempt.error
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()
        assert task.ticket.state == Ticket.State.WORK_STARTED

    def test_an_omitted_repository_decision_on_a_blank_record_is_refused(self) -> None:
        task = self._task(repos=["  "])

        attempt = record_result_envelope(task, _envelope(), phase="planning")

        task.ticket.refresh_from_db()
        assert "names no repository" in attempt.error
        assert task.ticket.state == Ticket.State.WORK_STARTED
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()

    def test_a_valid_repository_decision_on_a_blank_record_creates_its_checkout(self) -> None:
        task = self._task(repos=["", "  "], branch="7-fix")
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            clone = make_git_repo(workspace / "clones/acme/backend")
            run_git(clone, "remote", "add", "origin", "https://example.com/acme/backend.git")
            with (
                patch("teatree.core.runners.provision.get_overlay_for_ticket", return_value=_Acme()),
                patch("teatree.core.runners.provision.clone_root", return_value=workspace / "clones"),
                patch(
                    "teatree.core.runners.provision.worktree_root",
                    return_value=Path.home() / "workspace/t3-workspaces/acme",
                ),
                patch("teatree.core.runners.provision.git.cut_start_point", return_value="main"),
                self.captureOnCommitCallbacks(execute=True),
            ):
                record_result_envelope(task, _envelope(repos=["acme/backend"]), phase="planning")

            assert list(task.ticket.worktrees.values_list("repo_path", flat=True)) == ["acme/backend"]
            checkout = Path(task.ticket.worktrees.get().worktree_path)
            assert run_git(checkout, "branch", "--show-current") == "7-fix"
        task.ticket.refresh_from_db()
        assert task.ticket.repos == ["acme/backend"]
        assert task.ticket.state == Ticket.State.PLAN_RECORDED
        assert not DeferredQuestion.objects.filter(
            dedupe_marker__contains=provision_failure_marker(task.ticket_id)
        ).exists()

    def test_a_plan_that_changes_no_repository_says_so_with_an_empty_list(self) -> None:
        task = self._task()

        record_result_envelope(task, _envelope(repos=[]), phase="planning")

        task.ticket.refresh_from_db()
        assert (task.ticket.repos, task.ticket.state) == ([], Ticket.State.PLAN_RECORDED)

    def test_a_ticket_whose_repositories_are_already_named_needs_no_list_and_a_later_plan_can_add_one(self) -> None:
        task = self._task(repos=["acme/backend"])

        record_result_envelope(task, _envelope(), phase="planning")
        record_ticket_repos(task.ticket, ["acme/frontend"], reason="the form lives there")

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.PLAN_RECORDED
        assert task.ticket.repos == ["acme/backend", "acme/frontend"]

    def test_the_named_repositories_are_checked_out_on_the_ticket_branch_or_one_derived_for_it(self) -> None:
        for number, (branch, expected) in enumerate((("", "{}-ticket"), ("7-fix", "7-fix")), start=8):
            with (
                self.subTest(branch=branch),
                patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner,
            ):
                provisioner.return_value.run.return_value = RunnerResult(ok=True, detail="provisioned")
                task = self._task(branch=branch, number=number)

                with self.captureOnCommitCallbacks(execute=True):
                    record_result_envelope(task, _envelope(repos=["acme/backend"]), phase="planning")

                task.ticket.refresh_from_db()
                assert provisioner.return_value.run.call_count == 1
                assert task.ticket.extra["branch"] == expected.format(number)

    def test_a_plan_naming_a_repository_the_overlay_does_not_declare_is_refused_and_records_nothing(self) -> None:
        task = self._task(branch="7-fix")

        with (
            patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner,
            self.captureOnCommitCallbacks(execute=True),
        ):
            attempt = record_result_envelope(
                task, _envelope(repos=["acme/backend", "../../outside", "/abs/repo"]), phase="planning"
            )

        task.ticket.refresh_from_db()
        assert "../../outside" in attempt.error
        assert "/abs/repo" in attempt.error
        assert task.ticket.repos == []
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()
        provisioner.assert_not_called()

    def test_the_named_repositories_are_recorded_only_once_the_plan_itself_is_accepted(self) -> None:
        task = self._task()

        attempt = record_result_envelope(task, _envelope(repos=["acme/backend"], base_sha=""), phase="planning")

        task.ticket.refresh_from_db()
        assert "base_sha" in attempt.error
        assert task.ticket.repos == []

    def test_a_named_repository_that_fails_to_check_out_raises_the_provision_question(self) -> None:
        with (
            patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner,
            self.captureOnCommitCallbacks(execute=True),
        ):
            provisioner.return_value.run.return_value = RunnerResult(ok=False, detail="no clone of acme/backend")
            task = self._task(branch="7-fix")

            record_result_envelope(task, _envelope(repos=["acme/backend"]), phase="planning")

        question = DeferredQuestion.objects.get()
        assert "no clone of acme/backend" in question.question
        assert "Its plan is recorded, but its work has no checkout of this repo" in question.question
        assert provision_failure_marker(task.ticket_id) in question.dedupe_marker

    def test_a_smoke_plan_cannot_expand_its_recorded_repository(self) -> None:
        task = self._task(repos=["acme/backend"])
        approve_start(task.ticket, by="smoke test", source=StartSource.SMOKE_RUN)

        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            attempt = record_result_envelope(task, _envelope(repos=["acme/backend", "acme/frontend"]))

        task.ticket.refresh_from_db()
        assert task.ticket.repos == ["acme/backend"]
        assert "smoke" in attempt.error
        assert not PlanArtifact.objects.filter(ticket=task.ticket).exists()
        provisioner.assert_not_called()

    def test_a_smoke_plan_waits_until_provisioning_proves_its_checkout(self) -> None:
        task = self._task(repos=["acme/backend"])
        approve_start(task.ticket, by="smoke test", source=StartSource.SMOKE_RUN)

        with patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner:
            provisioner.return_value.run.return_value = RunnerResult(ok=True, detail="nothing to provision")
            attempt = record_result_envelope(task, _envelope(repos=["backend"]))

        provisioner.assert_called_once()
        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.WORK_STARTED
        assert not has_plan_decision(task.ticket)
        assert "acme/backend" in attempt.error
        assert is_environmental(attempt.failure_kind)
        assert not DeferredQuestion.objects.exists()

    def test_smoke_planning_can_finish_after_the_factory_recovers_the_clone(self) -> None:
        home = self.tmp_path / "home"
        worktrees = home / "workspace/t3-workspaces"
        worktrees.mkdir(parents=True)
        task = self._smoke_task(branch="7-fix")
        origin = make_git_repo(self.tmp_path / "origin")
        clone = self.tmp_path / "backend"
        envelope = _envelope(repos=["backend"], base_sha="")

        with (
            patch.object(Path, "home", return_value=home),
            patch("teatree.core.runners.provision.clone_root", return_value=self.tmp_path),
            patch("teatree.core.runners.provision.worktree_root", return_value=worktrees),
            patch("teatree.core.runners.provision.ensure_clone", side_effect=[None, clone]),
            patch("teatree.utils.git_remote_ops.remote_url", return_value="https://github.com/acme/backend.git"),
        ):
            refused = record_result_envelope(task, envelope)
            task.refresh_from_db()
            assert task.status == Task.Status.FAILED, refused.error
            assert is_environmental(refused.failure_kind)
            assert not has_plan_decision(task.ticket)
            assert not DeferredQuestion.objects.exists()
            run_git(self.tmp_path, "clone", str(origin), str(clone))
            task.reopen()
            task.claim(claimed_by="loop-slot")
            completed = record_result_envelope(task, envelope)

        task.refresh_from_db()
        assert not completed.error
        assert task.status == Task.Status.COMPLETED
        assert task.ticket.state == Ticket.State.PLAN_RECORDED
        assert PlanArtifact.objects.get(ticket=task.ticket).base_sha == run_git(origin, "rev-parse", "HEAD")
        checkout = Path(task.ticket.worktrees.get(repo_path="backend").worktree_path)
        assert run_git(checkout, "branch", "--show-current") == "7-fix"

    def test_a_smoke_planning_brief_cites_the_target_head_even_before_a_worktree_exists(self) -> None:
        task = self._smoke_task(target="release", project="Acme/backend")
        origin = make_git_repo(self.tmp_path / "origin")
        run_git(origin, "switch", "-c", "release")
        run_git(origin, "switch", "main")
        clone = self.tmp_path / "backend"
        run_git(self.tmp_path, "clone", str(origin), str(clone))
        run_git(origin, "switch", "release")
        run_git(origin, "commit", "--allow-empty", "-m", "target advances")
        target = run_git(origin, "rev-parse", "HEAD")

        with (
            patch("teatree.core.worktree.clone_paths.clone_root", return_value=self.tmp_path),
            patch("teatree.utils.git_remote_ops.remote_url", return_value="https://github.com/acme/backend.git"),
        ):
            brief = "\n".join(phase_specific_lines(task, []))

        assert target in brief
        assert not task.ticket.worktrees.exists()

    def test_a_same_name_clone_from_a_different_project_supplies_no_smoke_head(self) -> None:
        task = self._smoke_task()
        unrelated = make_git_repo(self.tmp_path / "unrelated" / "backend")
        run_git(self.tmp_path, "clone", unrelated.as_uri(), str(self.tmp_path / "backend"))
        wrong_head = run_git(unrelated, "rev-parse", "HEAD")

        with patch("teatree.core.worktree.clone_paths.clone_root", return_value=self.tmp_path):
            brief = "\n".join(phase_specific_lines(task, []))

        assert wrong_head not in brief

    def test_a_smoke_plan_base_must_be_on_the_declared_target_history(self) -> None:
        task = self._smoke_task(target="release")
        origin = make_git_repo(self.tmp_path / "origin")
        release_base = run_git(origin, "rev-parse", "HEAD")
        run_git(origin, "switch", "-c", "release")
        run_git(origin, "commit", "--allow-empty", "-m", "advance release")
        run_git(origin, "switch", "main")
        run_git(origin, "commit", "--allow-empty", "-m", "main only")
        wrong_base = run_git(origin, "rev-parse", "HEAD")
        self._checked_out(task, origin)

        with patch("teatree.utils.git_remote_ops.remote_url", return_value="https://github.com/acme/backend.git"):
            refused = record_result_envelope(task, _envelope(base_sha=wrong_base))
            task.refresh_from_db()
            assert task.status == Task.Status.FAILED, refused.error
            assert "target history" in refused.error
            assert not has_plan_decision(task.ticket)
            task.reopen()
            task.claim(claimed_by="loop-slot")
            accepted = record_result_envelope(task, _envelope(base_sha=release_base))

        assert accepted.error == ""
        assert PlanArtifact.objects.get(ticket=task.ticket).base_sha == release_base

    def test_a_legacy_smoke_plan_records_a_retryable_attempt_when_the_declaration_is_unreadable(self) -> None:
        task = self._smoke_task(legacy=True)
        with patch("teatree.config.repos_row.read_row", return_value=RowRead(None, readable=False)):
            attempt = record_result_envelope(task, _envelope(repos=["backend"]))

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.failure_kind == FailureKind.PROVISION_FAILED
        assert is_environmental(attempt.failure_kind)
        assert not has_plan_decision(task.ticket)
        assert not DeferredQuestion.objects.exists()

    def test_a_git_error_reading_the_smoke_target_history_is_an_environment_failure(self) -> None:
        task = self._smoke_task()
        origin = make_git_repo(self.tmp_path / "origin")
        base = run_git(origin, "rev-parse", "HEAD")
        self._checked_out(task, origin)

        with (
            patch("teatree.utils.git_remote_ops.remote_url", return_value="https://github.com/acme/backend.git"),
            patch("teatree.core.intake.ticket_checkout.replace_free_runner", return_value=lambda *_: (128, "")),
        ):
            attempt = record_result_envelope(task, _envelope(base_sha=base))

        assert attempt.failure_kind == FailureKind.PROVISION_FAILED
        assert is_environmental(attempt.failure_kind)
        assert not has_plan_decision(task.ticket)

    def test_a_malformed_repository_declaration_halts_the_smoke_plan_with_its_reason(self) -> None:
        task = self._smoke_task(legacy=True)
        with patch("teatree.config.repos_row.read_row", return_value=RowRead("not a table", readable=True)):
            attempt = record_result_envelope(task, _envelope(repos=["backend"]))

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "must be a table" in attempt.error
        assert recovery_strategy(attempt.failure_kind) is RecoveryStrategy.HALT
        assert not is_environmental(attempt.failure_kind)
        assert not has_plan_decision(task.ticket)

    def test_the_smoke_target_names_its_checkout_by_an_absolute_path(self) -> None:
        task = self._smoke_task()
        origin = make_git_repo(self.tmp_path / "origin")
        run_git(self.tmp_path, "clone", str(origin), str(self.tmp_path / "clones" / "backend"))
        self.monkeypatch.chdir(self.tmp_path)

        with (
            patch("teatree.core.worktree.clone_paths.clone_root", return_value=Path("clones")),
            patch("teatree.utils.git_remote_ops.remote_url", return_value="https://github.com/acme/backend.git"),
        ):
            target = smoke_planning_target(task.ticket, allow_clone=True)

        assert target is not None
        assert Path(target.checkout).is_absolute()

    def test_the_failure_question_of_a_recorded_plan_survives_the_heal_sweep_until_its_repository_is_out(self) -> None:
        with (
            patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner,
            self.captureOnCommitCallbacks(execute=True),
        ):
            provisioner.return_value.run.return_value = RunnerResult(ok=False, detail="no clone of acme/backend")
            task = self._task(branch="7-fix")

            record_result_envelope(task, _envelope(repos=["acme/backend"]), phase="planning")

        question = DeferredQuestion.objects.get()
        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.PLAN_RECORDED
        assert "ticket_add_repos" in question.question
        assert "workspace ticket" not in question.question
        assert withdraw_healed([question]) == [question]
        question.refresh_from_db()
        assert question.is_pending

        with tempfile.TemporaryDirectory() as root:
            checkout = make_git_repo(Path(root) / "backend")
            Worktree.objects.create(
                ticket=task.ticket,
                overlay="acme",
                repo_path="acme/backend",
                branch="7-fix",
                extra={"worktree_path": str(checkout)},
            )

            assert withdraw_healed([question]) == []

    def test_a_checkout_that_raises_still_records_the_plan_and_raises_the_provision_question(self) -> None:
        with (
            patch("teatree.core.intake.ticket_checkout.WorktreeProvisioner", autospec=True) as provisioner,
            self.captureOnCommitCallbacks(execute=True),
        ):
            provisioner.return_value.run.side_effect = RuntimeError("the clone root is unreadable")
            task = self._task(branch="7-fix")

            attempt = record_result_envelope(task, _envelope(repos=["acme/backend"]), phase="planning")

        task.ticket.refresh_from_db()
        assert (attempt.error, task.ticket.state) == ("", Ticket.State.PLAN_RECORDED)
        assert "the clone root is unreadable" in DeferredQuestion.objects.get().question
