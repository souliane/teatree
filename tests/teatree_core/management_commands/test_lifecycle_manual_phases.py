"""Manual phase recording preserves gates without queuing another worker."""

import io
from pathlib import Path

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.utils import git
from tests._git_repo import run_git
from tests._mutant_table_kit import commit
from tests.teatree_core.conftest import (
    record_maker_review_for_test,
    record_review_context_for_test,
    record_test_run_for_test,
)
from tests.teatree_core.merge.partial_merge_helpers import activate_factory_off
from tests.teatree_core.models._shared import _init_repo_with_branch
from tests.teatree_core.models.test_plan_artifact_record import _full_adequacy


class TestManualPhaseVisits(TestCase):
    @pytest.fixture(autouse=True)
    def _temporary_root(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    def _planned_ticket(self, state: str) -> Ticket:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=state)
        PlanArtifact.record(
            ticket=ticket,
            plan_text="Implement the fixture with explicit phase evidence and no scheduled follow-up",
            recorded_by="manual-planner",
            base_sha="a" * 40,
            adequacy=_full_adequacy(),
        )
        return ticket

    def test_coding_can_advance_without_creating_a_testing_task(self) -> None:
        activate_factory_off()
        ticket = self._planned_ticket(Ticket.State.PLAN_RECORDED)

        call_command(
            "lifecycle",
            "visit-phase",
            str(ticket.pk),
            "coding",
            agent_id="manual-coder",
            schedule_followup=False,
        )

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert "coding" in ticket.aggregate_phase_records()[0]
        assert not Task.objects.exists()

    def test_direct_coding_uses_the_same_no_followup_contract(self) -> None:
        activate_factory_off()
        ticket = self._planned_ticket(Ticket.State.WORK_STARTED)

        ticket.code_direct(schedule_followup=False)
        ticket.save()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert not Task.objects.exists()

    def test_no_followup_refuses_unsupported_phases_before_recording_a_visit(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)

        with pytest.raises(SystemExit) as refusal:
            call_command("lifecycle", "visit-phase", str(ticket.pk), "shipping", schedule_followup=False)

        ticket.refresh_from_db()
        assert refusal.value.code == 1
        assert ticket.state == Ticket.State.CODED
        assert not ticket.sessions.exists()
        assert not Task.objects.exists()

    def test_testing_can_advance_without_creating_a_review_task(self) -> None:
        activate_factory_off()
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        record_test_run_for_test(ticket, self.tmp_path)

        result = call_command(
            "lifecycle",
            "visit-phase",
            str(ticket.pk),
            "testing",
            agent_id="manual-tester",
            schedule_followup=False,
        )

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert ticket.extra["tests_passed"] is True
        assert "tested" in result
        assert "testing" in ticket.aggregate_phase_records()[0]
        assert not Task.objects.exists()

    def test_default_testing_still_schedules_its_review(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        record_test_run_for_test(ticket, self.tmp_path)

        call_command("lifecycle", "visit-phase", str(ticket.pk), "testing", agent_id="tester")

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert list(Task.objects.values_list("phase", flat=True)) == ["reviewing"]

    def _refused_testing_visit(self, ticket: Ticket) -> str:
        stderr = io.StringIO()
        with pytest.raises(SystemExit) as refusal:
            call_command("lifecycle", "visit-phase", str(ticket.pk), "testing", agent_id="tester", stderr=stderr)
        assert refusal.value.code == 1
        return stderr.getvalue()

    def test_manual_visit_without_a_test_run_records_not_tested(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)

        refusal = self._refused_testing_visit(ticket)

        ticket.refresh_from_db()
        assert "Not tested" in refusal
        assert ticket.state == Ticket.State.CODED
        assert ticket.extra["tests_passed"] is None
        assert "testing" not in ticket.aggregate_phase_records()[0]
        assert not Task.objects.exists()

    def test_passing_command_evidence_expires_after_a_new_commit(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        checkout = record_test_run_for_test(ticket, self.tmp_path)
        commit(checkout, {"README.md": "Another change\n"})

        assert "Not tested" in self._refused_testing_visit(ticket)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert ticket.extra["tests_passed"] is None

    def test_reviewing_can_advance_with_existing_evidence_without_a_shipping_task(self) -> None:
        activate_factory_off()
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        repo = self.tmp_path / "review"
        _init_repo_with_branch(repo, branch="feature", commits_ahead=1)
        run_git(repo, "update-ref", "refs/remotes/origin/main", "main")
        Worktree.objects.create(
            ticket=ticket, repo_path=str(repo), branch="feature", extra={"worktree_path": str(repo)}
        )
        record_maker_review_for_test(ticket, git.head_sha(str(repo)))
        assert ticket.has_shippable_diff()
        record_review_context_for_test(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="independent-reviewer")
        evidence = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)

        call_command(
            "lifecycle",
            "visit-phase",
            str(ticket.pk),
            "reviewing",
            agent_id="cold-reviewer",
            schedule_followup=False,
        )

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert "reviewing" in ticket.aggregate_phase_records()[0]
        assert list(Task.objects.values_list("pk", flat=True)) == [evidence.pk]

    def test_no_followup_does_not_replace_independent_review_evidence(self) -> None:
        activate_factory_off()
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        record_review_context_for_test(ticket)

        call_command(
            "lifecycle",
            "visit-phase",
            str(ticket.pk),
            "reviewing",
            agent_id="cold-reviewer",
            schedule_followup=False,
        )

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert not Task.objects.exists()
