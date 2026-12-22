"""An e2e run counts as having executed a spec only through a result at the ticket's head, recorded during this attempt."""

from pathlib import Path

import pytest

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.modelkit.task_failure_taxonomy import FailureKind, is_environmental
from teatree.core.models import E2EBypassApproval, E2eMandatoryRun, Session, Task, TaskAttempt, Ticket, Worktree
from tests._git_forge_fixtures import GitForge

pytestmark = pytest.mark.usefixtures("e2e_scene")

CLIENT = "example-group/example-client"
ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/86"
OTHER_HEAD = "e" * 40
_SPEC = "specs/shop/auth/sign-up.spec.ts"
# The shape a slot e2e run returned when the spec never reached its assertions on either tenant.
_ENVELOPE_WITH_NO_SPEC_RESULT = {
    "summary": "E2E phase NOT done: the spec never reached its assertions on either tenant.",
    "tests_run": [f"t3 teatree run e2e {_SPEC} --target local"],
    "tests_passed": ["verify-gates: all gate stages green"],
    "tests_failed": ["global setup: API did not become ready within 600s", "open the sign-up page: TimeoutError"],
    "needs_user_input": False,
}


def _ticket(tmp_path: Path, name: str = "checkout") -> tuple[Ticket, GitForge]:
    forge = GitForge(tmp_path / name)
    forge.commit({"README.txt": "base"})
    ticket = Ticket.objects.create(
        overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.PR_OPENED, issue_url=ISSUE
    )
    Worktree.objects.create(
        overlay="t3-teatree",
        ticket=ticket,
        repo_path="example-client",
        branch="main",
        extra={"worktree_path": str(forge.root)},
    )
    return ticket, forge


def _claimed_e2e_task(tmp_path: Path) -> tuple[Task, GitForge]:
    ticket, forge = _ticket(tmp_path)
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="e2e"), phase="e2e"
    )
    task.claim(claimed_by="loop-slot")
    return task, forge


def _bypass(ticket: Ticket, head: str) -> None:
    ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": "the owner decided to skip the e2e run"}})
    E2EBypassApproval.record(ticket=ticket, head_sha=head, approver_id="a.reviewer")


def _finish_with_no_spec_result(task: Task) -> TaskAttempt:
    return record_result_envelope(task, dict(_ENVELOPE_WITH_NO_SPEC_RESULT), phase="e2e")


def _assert_failed_as_an_environment_failure(task: Task, attempt: TaskAttempt) -> None:
    task.refresh_from_db()
    assert task.status == Task.Status.FAILED
    assert task.failure_kind == FailureKind.RESULT_ERROR
    assert attempt.failure_kind == FailureKind.RESULT_ERROR
    assert is_environmental(task.failure_kind)
    assert "no spec result" in attempt.error
    assert not task.ticket.tasks.filter(phase="e2e_reviewing").exists()


@pytest.mark.django_db
class TestAnE2eRunThatExecutedNoSpec:
    def test_it_ends_failed_as_an_environment_failure_and_records_no_evidence(self, tmp_path: Path) -> None:
        task, _forge = _claimed_e2e_task(tmp_path)

        attempt = _finish_with_no_spec_result(task)

        _assert_failed_as_an_environment_failure(task, attempt)
        assert not E2eMandatoryRun.objects.filter(ticket=task.ticket).exists()

    def test_a_retry_that_died_in_setup_gets_no_credit_for_the_attempt_before_it(self, tmp_path: Path) -> None:
        task, forge = _claimed_e2e_task(tmp_path)
        first_head = forge.head
        E2eMandatoryRun.record(ticket=task.ticket, head_sha=first_head, spec=_SPEC, result="red")
        task.fail_claimed(reason="result_error: the first attempt's envelope was refused")
        task.reopen()
        retry_head = forge.commit({"fix.txt": "fix"})
        task.claim(claimed_by="loop-slot")

        attempt = _finish_with_no_spec_result(task)

        _assert_failed_as_an_environment_failure(task, attempt)
        assert retry_head != first_head
        assert list(E2eMandatoryRun.objects.values_list("head_sha", flat=True)) == [first_head]

    def test_a_result_at_another_head_does_not_count(self, tmp_path: Path) -> None:
        task, _forge = _claimed_e2e_task(tmp_path)
        E2eMandatoryRun.record(ticket=task.ticket, head_sha=OTHER_HEAD, spec=_SPEC, result="red")

        _assert_failed_as_an_environment_failure(task, _finish_with_no_spec_result(task))

    def test_a_result_of_another_ticket_at_the_same_head_does_not_count(self, tmp_path: Path) -> None:
        task, forge = _claimed_e2e_task(tmp_path)
        other = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.PR_OPENED)
        E2eMandatoryRun.record(ticket=other, head_sha=forge.head, spec=_SPEC, result="red")

        _assert_failed_as_an_environment_failure(task, _finish_with_no_spec_result(task))

    def test_a_result_recorded_before_this_attempt_started_does_not_count_at_the_same_head(
        self, tmp_path: Path
    ) -> None:
        task, forge = _claimed_e2e_task(tmp_path)
        E2eMandatoryRun.record(ticket=task.ticket, head_sha=forge.head, spec=_SPEC, result="red")
        task.fail_claimed(reason="result_error: the first attempt's envelope was refused")
        task.reopen()
        task.claim(claimed_by="loop-slot")

        _assert_failed_as_an_environment_failure(task, _finish_with_no_spec_result(task))

    def test_a_bypass_recorded_at_the_head_stands_in_for_the_spec_result(self, tmp_path: Path) -> None:
        task, forge = _claimed_e2e_task(tmp_path)
        _bypass(task.ticket, forge.head)

        attempt = _finish_with_no_spec_result(task)

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.failure_kind == ""

    def test_a_bypass_recorded_at_another_head_does_not_count(self, tmp_path: Path) -> None:
        task, _forge = _claimed_e2e_task(tmp_path)
        _bypass(task.ticket, OTHER_HEAD)

        _assert_failed_as_an_environment_failure(task, _finish_with_no_spec_result(task))


@pytest.mark.django_db
class TestAnE2eRunThatExecutedASpec:
    def test_a_result_at_the_head_recorded_during_this_attempt_completes_the_task(self, tmp_path: Path) -> None:
        task, forge = _claimed_e2e_task(tmp_path)
        E2eMandatoryRun.record(ticket=task.ticket, head_sha=forge.head, spec=_SPEC, result="red")

        _finish_with_no_spec_result(task)

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert TaskAttempt.objects.get(task=task).failure_kind == ""
