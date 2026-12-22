"""A ticket whose change is visible in the application is e2e-validated between testing and its self-review.

Every case completes real tasks on real rows against a real git checkout; nothing is faked. The controls are the
tickets that must keep today's route (no visible change, a reviewer ticket, a stale or missing run) and the
completions that must stop instead of advancing.
"""

from pathlib import Path

import pytest

from teatree.core.gates.dod_gate import DodLocalE2EError, check_local_e2e_dod
from teatree.core.models import (
    E2eMandatoryRun,
    PullRequest,
    ReviewVerdict,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
)
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import publish_e2e_checkout, published_e2e_requests

pytestmark = pytest.mark.usefixtures("e2e_scene", published_e2e_requests.__name__)

CLIENT = "example-group/example-client"
CLIENT_ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/86"
NOTE = f"https://gitlab.com/{CLIENT}/-/merge_requests/9001#note_5001"
VISIBLE = "libs/feature/src/lib/page.ts"
INVISIBLE = "docs/notes.md"
SPEC = "e2e/specs/specs/page.spec.ts"
PASSED_TESTS = {"tests_run": [{"name": "suite", "passed": True}], "tests_passed": 1}


def _ticket(
    tmp_path: Path,
    *,
    changed: str,
    role: str = Ticket.Role.AUTHOR,
    repo: str = "example-client",
    with_mr: bool = True,
):
    forge = GitForge(tmp_path / "checkout")
    forge.commit({"README.txt": "base"})
    forge.checkout("feature", new=True)
    forge.commit({changed: "changed", **({} if changed == INVISIBLE else {SPEC: "spec"})})
    forge._git("config", "teatree.targetBranch", "refs/heads/main")
    ticket = planned_ticket(Ticket.State.CODED)
    ticket.issue_url = CLIENT_ISSUE
    ticket.role = role
    ticket.save()
    Worktree.objects.create(
        overlay="t3-teatree", ticket=ticket, repo_path=repo, branch="feature", extra={"worktree_path": str(forge.root)}
    )
    if with_mr:
        request = PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=NOTE.split("#", maxsplit=1)[0], repo=CLIENT, iid="9001"
        )
        publish_e2e_checkout(request.url, str(forge.root))
    return ticket, forge


def _finish(ticket: Ticket, phase: str, result: dict[str, object]) -> Task:
    task = ticket.tasks.filter(phase=phase, status=Task.Status.PENDING).first() or Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id=phase), phase=phase
    )
    task.claim(claimed_by="loop")
    TaskAttempt.objects.create(task=task, exit_code=0, result=result)
    task.complete()
    ticket.refresh_from_db()
    return task


def _pending(ticket: Ticket) -> list[str]:
    return sorted(ticket.tasks.filter(status=Task.Status.PENDING).values_list("phase", flat=True))


def _tested(tmp_path: Path, *, changed: str = VISIBLE) -> tuple[Ticket, GitForge]:
    ticket, forge = _ticket(tmp_path, changed=changed)
    _finish(ticket, "testing", PASSED_TESTS)
    return ticket, forge


def _run(ticket: Ticket, forge: GitForge, *, result: str, posted_url: str = NOTE, head: str = "") -> None:
    E2eMandatoryRun.record_evidence(
        ticket=ticket,
        head_sha=head or forge.head,
        spec=SPEC,
        evidence=E2eRunEvidence(result=result, posted_url=posted_url, target="dev"),
    )


def _review(head: str, verdict: str) -> dict[str, object]:
    findings = [{"severity": "high", "kind": "blocking", "basis": "executed", "summary": "selector is brittle"}]
    return {
        "review_verdict": {"verdict": verdict, "reviewed_sha": head, "findings": findings if verdict == "hold" else []}
    }


def _record_on_the_mr(ticket: Ticket, head: str, verdict: str) -> None:
    pull_request = ticket.pull_requests.get()
    ReviewVerdict.record(
        pr_id=int(pull_request.iid),
        slug=pull_request.repo,
        reviewed_sha=head,
        verdict=verdict,
        reviewer_identity="e2e-reviewer",
        ticket=ticket,
        evidence_gaps=["tests_unavailable"] if verdict == "unverified" else None,
    )


def _backend_checkout(tmp_path: Path, ticket: Ticket) -> GitForge:
    forge = GitForge(tmp_path / "backend")
    forge.commit({"README.txt": "base"})
    forge.checkout("feature", new=True)
    forge.commit({"docs/api-notes.md": "changed"})
    forge._git("config", "teatree.targetBranch", "refs/heads/main")
    Worktree.objects.create(
        overlay="t3-teatree",
        ticket=ticket,
        repo_path="example-product",
        branch="feature",
        extra={"worktree_path": str(forge.root)},
    )
    return forge


def _deployed_run(ticket: Ticket, forge: GitForge, *, result: str = "green") -> None:
    E2eMandatoryRun.record_evidence(
        ticket=ticket,
        head_sha=forge.head,
        spec=SPEC,
        evidence=E2eRunEvidence(result=result, posted_url=NOTE, target="dev"),
    )


def _wedge(ticket: Ticket) -> str:
    return " ".join(
        DeferredQuestion.objects.filter(dedupe_marker__startswith=f"fsm-wedge:{ticket.pk}:").values_list(
            "question", flat=True
        )
    )


@pytest.mark.django_db
class TestTestingRoutesAVisibleChangeToE2e:
    def test_a_visible_change_gets_exactly_one_e2e_task_and_no_review(self, tmp_path: Path) -> None:
        ticket, _forge = _tested(tmp_path)

        assert ticket.state == Ticket.State.TESTED
        assert _pending(ticket) == ["e2e"]

    def test_a_change_nobody_sees_goes_on_to_review_as_before(self, tmp_path: Path) -> None:
        ticket, _forge = _tested(tmp_path, changed=INVISIBLE)

        assert _pending(ticket) == ["reviewing"]

    def test_a_reviewer_ticket_is_never_routed_to_e2e(self, tmp_path: Path) -> None:
        ticket, _forge = _ticket(tmp_path, changed=VISIBLE, role=Ticket.Role.REVIEWER)

        assert ticket.schedule_after_testing().phase == "reviewing"

    def test_a_ticket_in_a_repo_outside_the_mandatory_scope_goes_on_to_review(self, tmp_path: Path) -> None:
        ticket, _forge = _ticket(tmp_path, changed=VISIBLE)
        ticket.issue_url = "https://gitlab.com/example-group/example-product/-/work_items/1"
        ticket.save()
        ticket.worktrees.update(repo_path="example-product")
        ticket.pull_requests.update(
            repo="example-group/example-product",
            url="https://gitlab.com/example-group/example-product/-/merge_requests/9001",
        )

        assert ticket.schedule_after_testing().phase == "reviewing"

    def test_a_request_that_owes_e2e_waits_for_its_checkout(self, tmp_path: Path) -> None:
        ticket, _forge = _ticket(tmp_path, changed=VISIBLE)
        ticket.worktrees.all().delete()

        assert ticket.schedule_after_testing() is None

    def test_a_request_with_an_unreadable_checkout_waits_to_schedule_its_e2e(self, tmp_path: Path) -> None:
        ticket, _forge = _ticket(tmp_path, changed=VISIBLE)
        ticket.worktrees.update(extra={"worktree_path": str(tmp_path / "gone")})

        assert ticket.schedule_after_testing() is None

    def test_the_e2e_task_is_reused_while_in_flight_and_minted_again_at_a_new_head(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        first = ticket.tasks.get(phase="e2e")

        assert ticket.schedule_after_testing().pk == first.pk
        first.claim(claimed_by="loop")
        first.fail(reason="superseded", by_holder=True)
        forge.commit({"libs/feature/src/lib/more.ts": "newer"})
        publish_e2e_checkout(NOTE.split("#", maxsplit=1)[0], str(forge.root))

        assert ticket.schedule_after_testing().pk != first.pk


@pytest.mark.django_db
class TestAFinishedE2eTaskIsJudgedByTheRunItRecorded:
    def test_a_green_run_with_posted_evidence_schedules_one_e2e_review_and_no_review_or_shipping(
        self, tmp_path: Path
    ) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="green")

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == ["e2e_reviewing"]
        assert ticket.state == Ticket.State.TESTED

    def test_a_first_red_run_queues_one_e2e_repair_naming_the_failing_spec_and_no_review(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="red", posted_url="")

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == ["e2e"]
        repair = ticket.tasks.get(phase="e2e", status=Task.Status.PENDING)
        assert SPEC in repair.execution_reason
        assert "No trace was captured" in repair.execution_reason
        assert _wedge(ticket) == ""
        assert ticket.state == Ticket.State.TESTED

    def test_the_repair_names_the_trace_the_run_command_recorded(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="red", posted_url="")
        ticket.merge_extra(set_keys={"e2e_last_run": {"head": forge.head, "trace": "/artifacts/trace.zip"}})

        _finish(ticket, "e2e", {})

        assert "/artifacts/trace.zip" in ticket.tasks.get(phase="e2e", status=Task.Status.PENDING).execution_reason

    def test_a_red_run_after_the_repair_stops_the_ticket_and_names_the_failing_spec(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="red", posted_url="")
        _finish(ticket, "e2e", {})

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == []
        assert SPEC in _wedge(ticket)
        assert "No trace was captured" in _wedge(ticket)
        assert not E2eMandatoryRun.has_green_evidence(ticket, forge.head)

    def test_a_red_run_after_an_e2e_review_hold_still_gets_its_one_repair(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="green")
        _finish(ticket, "e2e", {})
        _record_on_the_mr(ticket, forge.head, "hold")
        _finish(ticket, "e2e_reviewing", _review(forge.head, "hold"))
        _run(ticket, forge, result="red", posted_url="")

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == ["e2e"]
        assert SPEC in ticket.tasks.get(phase="e2e", status=Task.Status.PENDING).execution_reason
        assert _wedge(ticket) == ""

    def test_a_red_run_at_a_new_head_after_an_earlier_green_lap_gets_a_repair(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="green")
        _finish(ticket, "e2e", {})
        forge.commit({"libs/feature/src/lib/page.ts": "reworked"})
        _run(ticket, forge, result="red", posted_url="")

        _finish(ticket, "e2e", {})

        assert "e2e" in _pending(ticket)
        assert _wedge(ticket) == ""

    def test_the_repair_names_the_commands_a_slot_records_its_run_with(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="red", posted_url="")

        _finish(ticket, "e2e", {})

        reason = ticket.tasks.get(phase="e2e", status=Task.Status.PENDING).execution_reason
        assert "run e2e" in reason
        assert "lifecycle record-e2e-run" in reason
        assert "--target local" in reason

    def test_a_green_run_after_the_repair_schedules_the_e2e_review(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="red", posted_url="")
        _finish(ticket, "e2e", {})
        forge.commit({"libs/feature/src/lib/page.ts": "fixed"})
        _run(ticket, forge, result="green")

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == ["e2e_reviewing"]

    def test_an_agent_that_reports_green_without_a_recorded_run_advances_nothing(self, tmp_path: Path) -> None:
        ticket, _forge = _tested(tmp_path)

        _finish(ticket, "e2e", {"summary": "all green"})

        assert _pending(ticket) == []
        assert "no green run whose evidence is posted" in _wedge(ticket)

    def test_a_green_run_at_a_head_the_branch_has_moved_past_does_not_count(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="green")
        forge.commit({"libs/feature/src/lib/more.ts": "newer"})

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == []

    def test_an_e2e_task_on_a_ticket_that_is_not_at_tested_keeps_the_free_form_no_op(self, tmp_path: Path) -> None:
        ticket, forge = _ticket(tmp_path, changed=VISIBLE)
        _run(ticket, forge, result="green")

        _finish(ticket, "e2e", {})

        assert ticket.state == Ticket.State.CODED
        assert _pending(ticket) == []
        assert _wedge(ticket) == ""


@pytest.mark.django_db
class TestAFinishedE2eReviewResumesOrReturnsTheTicket:
    def _reviewed(self, tmp_path: Path, verdict: str, *, head: str = "") -> Ticket:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="green")
        _finish(ticket, "e2e", {})
        _record_on_the_mr(ticket, head or forge.head, verdict)
        _finish(ticket, "e2e_reviewing", _review(head or forge.head, verdict))
        return ticket

    def test_a_passed_review_leaves_one_review_task_and_no_shipping(self, tmp_path: Path) -> None:
        ticket = self._reviewed(tmp_path, "merge_safe")

        assert _pending(ticket) == ["reviewing"]
        assert ticket.tasks.get(phase="reviewing").parent_task.phase == "e2e_reviewing"

    def test_a_held_review_queues_an_e2e_repair_carrying_its_findings_and_no_review(self, tmp_path: Path) -> None:
        ticket = self._reviewed(tmp_path, "hold")

        assert _pending(ticket) == ["e2e"]
        assert "selector is brittle" in ticket.tasks.get(phase="e2e", status=Task.Status.PENDING).execution_reason

    def test_an_unverified_review_advances_nothing(self, tmp_path: Path) -> None:
        ticket = self._reviewed(tmp_path, "unverified")

        assert _pending(ticket) == []
        assert "neither passes nor holds" in _wedge(ticket)

    def test_a_verdict_on_another_head_advances_nothing(self, tmp_path: Path) -> None:
        ticket = self._reviewed(tmp_path, "merge_safe", head="a" * 40)

        assert _pending(ticket) == []
        assert "no verdict for the current head" in _wedge(ticket)


@pytest.mark.django_db
class TestOnlyARunAtTheHeadOfARepoInTheMandatoryScopeCounts:
    """A ticket with a second checkout outside the scope: its e2e run is the one at the frontend's head."""

    def test_a_green_run_at_the_other_repos_head_does_not_pass_the_e2e_task(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        backend = _backend_checkout(tmp_path, ticket)
        _run(ticket, backend, result="green")

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == []
        assert forge.head[:12] in _wedge(ticket)
        assert backend.head[:12] not in _wedge(ticket)

    def test_a_green_run_at_the_frontends_head_passes_with_the_other_checkout_present(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _backend_checkout(tmp_path, ticket)
        _run(ticket, forge, result="green")

        _finish(ticket, "e2e", {})

        assert _pending(ticket) == ["e2e_reviewing"]

    def test_a_red_run_at_the_other_repos_head_still_outweighs_a_green_one(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        backend = _backend_checkout(tmp_path, ticket)
        _run(ticket, forge, result="green")
        _run(ticket, backend, result="red", posted_url="")

        _finish(ticket, "e2e", {})

        assert "e2e_reviewing" not in _pending(ticket)

    def test_an_e2e_review_of_the_other_repos_head_advances_nothing(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        backend = _backend_checkout(tmp_path, ticket)
        _run(ticket, forge, result="green")
        _finish(ticket, "e2e", {})

        _record_on_the_mr(ticket, backend.head, "merge_safe")
        _finish(ticket, "e2e_reviewing", _review(backend.head, "merge_safe"))

        assert _pending(ticket) == []
        assert "no verdict for the current head" in _wedge(ticket)

    def test_the_ship_gate_refuses_a_green_run_at_the_other_repos_head(self, tmp_path: Path) -> None:
        ticket, _forge = _tested(tmp_path)
        ticket.repos = ["example-client", "example-product"]
        ticket.save()
        _deployed_run(ticket, _backend_checkout(tmp_path, ticket))

        with pytest.raises(DodLocalE2EError):
            check_local_e2e_dod(ticket)

    def test_the_ship_gate_accepts_a_green_run_at_the_frontends_head(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        ticket.repos = ["example-client", "example-product"]
        ticket.save()
        _backend_checkout(tmp_path, ticket)
        _deployed_run(ticket, forge)

        check_local_e2e_dod(ticket)

    def test_a_ticket_with_no_checkout_in_the_scope_keeps_every_checkout_head(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        ticket.repos = ["example-client"]
        ticket.save()
        ticket.worktrees.update(repo_path="example-product")
        _deployed_run(ticket, forge)

        check_local_e2e_dod(ticket)


@pytest.mark.django_db
class TestTheRedRepairAsksForTheFixToBePushedBeforeTheNewRun:
    def test_the_repair_says_to_commit_and_push_the_fix_and_record_at_the_new_head(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path)
        _run(ticket, forge, result="red", posted_url="")

        _finish(ticket, "e2e", {})

        reason = ticket.tasks.get(phase="e2e", status=Task.Status.PENDING).execution_reason
        assert "Commit and push the fix" in reason
        assert "--head-sha <new head>" in reason
