"""A recorded e2e run keeps counting at a later head when only test plans changed in between.

One real git checkout per case: the run is recorded at a head, commits follow, and every site that binds a recorded run
to a head must give the same answer: the end-of-attempt check, the review request, the ship gate and the finding that
routes the finished e2e task. A later commit that touches anything outside ``test-plans/``, or that is not on the
run's own line of history, takes the run away again exactly as before.
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from teatree.agent_sandbox.e2e_tenant import customer_of
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.landing_verification import e2e_spec_unexecuted_error
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY, DodLocalE2EError, check_e2e_before_review
from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.models import E2eMandatoryRun, PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.models.ticket_e2e_route import E2eOutcome, e2e_finding
from teatree.core.overlay_loader import get_overlay
from tests._e2e_suite_kit import suite_forge
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket

pytestmark = pytest.mark.usefixtures("e2e_scene")

CLIENT = "example-group/example-client"
ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/86"
NOTE = f"https://gitlab.com/{CLIENT}/-/merge_requests/9001#note_5001"
VISIBLE = "libs/feature/src/lib/page.ts"
STAYS_VISIBLE = "libs/feature/src/lib/stays.ts"
SPEC_FILE = "e2e/specs/specs/page.spec.ts"
OTHER_SPEC = "e2e/specs/specs/other.spec.ts"
PLAN = "test-plans/example-client-8986.md"
ENVELOPE = {
    "summary": "recorded the run",
    "tests_run": ["t3 teatree run e2e"],
    "tests_passed": ["the spec passed"],
    "needs_user_input": False,
}


class Scene:
    """A UI ticket whose e2e task is claimed and whose green run on DEV is recorded at the checkout head."""

    def __init__(self, tmp_path: Path) -> None:
        self.forge = GitForge(tmp_path / "checkout")
        self.forge.commit({"README.txt": "base"})
        self.forge.checkout("feature", new=True)
        self.forge.commit({VISIBLE: "page", STAYS_VISIBLE: "stays", SPEC_FILE: "spec", "test-plans/old.md": "old"})
        self.forge._git("update-ref", "refs/remotes/origin/main", "refs/heads/main")
        self.forge._git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.ticket = planned_ticket(Ticket.State.TESTED)
        self.ticket.issue_url = ISSUE
        self.ticket.repos = ["example-client"]
        self.ticket.save()
        with suite_forge():
            get_overlay("t3-teatree").prepare_e2e_evidence(self.ticket)
        self.ticket.refresh_from_db()
        self.customer = customer_of(self.ticket)
        PullRequest.objects.create(
            ticket=self.ticket, overlay="t3-teatree", url=NOTE.split("#", maxsplit=1)[0], repo=CLIENT, iid="9001"
        )
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-client",
            branch="feature",
            extra={"worktree_path": str(self.forge.root)},
        )
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket, agent_id="e2e"), phase="e2e"
        )
        self.task.claim(claimed_by="loop-slot")
        self.recorded_head = self.forge.head
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=self.recorded_head,
            spec=SPEC_FILE,
            evidence=E2eRunEvidence(result="green", posted_url=NOTE, target="dev", tenant=self.customer),
        )

    def end_of_attempt(self) -> bool:
        return e2e_spec_unexecuted_error(self.task, phase="e2e") == ""

    def review_request(self) -> bool:
        self.ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})
        try:
            check_e2e_before_review(self.ticket)
        except DodLocalE2EError:
            return False
        return True

    def ship_gate(self) -> bool:
        refusal = evaluate_e2e_mandatory(
            self.ticket, read_head=lambda: self.forge.head, read_diff=lambda: [VISIBLE, SPEC_FILE]
        )
        return refusal == ""

    def routed_finding(self) -> bool:
        return e2e_finding(self.ticket).outcome is E2eOutcome.PUBLISHED_GREEN


SITES: dict[str, Callable[[Scene], bool]] = {
    "end_of_attempt": Scene.end_of_attempt,
    "review_request": Scene.review_request,
    "ship_gate": Scene.ship_gate,
    "routed_finding": Scene.routed_finding,
}


def _no_commit(scene: Scene) -> None:
    del scene


def _one_plan_commit(scene: Scene) -> None:
    scene.forge.commit({PLAN: "the run passed"}, "record the passing run in the test plan")


def _several_plan_commits(scene: Scene) -> None:
    scene.forge.commit({PLAN: "the run passed"}, "plan one")
    scene.forge.commit({PLAN: "the run passed twice", "test-plans/evidence/a.png": "png"}, "plan two")
    scene.forge.commit({"test-plans/old.md": None}, "plan three")


def _plan_and_spec_in_one_commit(scene: Scene) -> None:
    scene.forge.commit({PLAN: "the run passed", SPEC_FILE: "a different spec"}, "plan and spec")


def _source_change_then_its_revert_then_a_plan(scene: Scene) -> None:
    scene.forge.commit({VISIBLE: "changed"}, "change the page")
    scene.forge.commit({VISIBLE: "page"}, "revert the page")
    scene.forge.commit({PLAN: "the run passed"}, "plan")


def _source_file_moved_into_the_plans(scene: Scene) -> None:
    scene.forge.commit({VISIBLE: None, "test-plans/page.ts": "page"}, "move the page")


def _plan_commit_on_a_rewritten_line(scene: Scene) -> None:
    scene.forge.commit({PLAN: "the run passed"}, "plan as recorded")
    scene.ticket.e2e_mandatory_runs.update(head_sha=scene.forge.head)
    scene.forge._git("reset", "-q", "--hard", "HEAD~1")
    scene.forge.commit({PLAN: "the run passed, reworded"}, "plan as rewritten")


COUNTS = [
    pytest.param(_no_commit, id="the-run-is-at-the-current-head"),
    pytest.param(_one_plan_commit, id="one-plan-only-commit-after-the-run"),
    pytest.param(_several_plan_commits, id="several-plan-only-commits-after-the-run"),
]
DOES_NOT_COUNT = [
    pytest.param(_plan_and_spec_in_one_commit, id="a-plan-and-a-spec-in-one-commit"),
    pytest.param(_source_change_then_its_revert_then_a_plan, id="a-source-change-that-was-reverted-in-between"),
    pytest.param(_source_file_moved_into_the_plans, id="a-source-file-moved-under-test-plans"),
    pytest.param(_plan_commit_on_a_rewritten_line, id="a-plan-commit-whose-history-does-not-hold-the-run"),
]


@pytest.mark.django_db
@pytest.mark.parametrize("site", SITES)
class TestEverySiteAnswersTheSameWayForARecordedRun:
    @pytest.mark.parametrize("move_on", COUNTS)
    def test_the_run_counts(self, tmp_path: Path, site: str, move_on: Callable[[Scene], None]) -> None:
        scene = Scene(tmp_path)
        assert SITES[site](scene)

        move_on(scene)

        assert SITES[site](scene)

    @pytest.mark.parametrize("move_on", DOES_NOT_COUNT)
    def test_the_run_does_not_count(self, tmp_path: Path, site: str, move_on: Callable[[Scene], None]) -> None:
        scene = Scene(tmp_path)
        assert SITES[site](scene)

        move_on(scene)

        assert not SITES[site](scene)


@pytest.mark.django_db
class TestAnAttemptThatCommittedItsPlanAfterRecordingTheRun:
    def test_the_attempt_completes_and_the_next_step_reviews_the_evidence(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        _one_plan_commit(scene)

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        scene.task.refresh_from_db()
        assert scene.task.status == Task.Status.COMPLETED
        assert attempt.failure_kind == ""
        assert scene.ticket.tasks.filter(phase="e2e_reviewing").exists()

    def test_a_source_commit_after_the_run_still_fails_the_attempt(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        _plan_and_spec_in_one_commit(scene)

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        scene.task.refresh_from_db()
        assert scene.task.status == Task.Status.FAILED
        assert "no spec result" in attempt.error


@pytest.mark.django_db
class TestARedRunFollowsTheSameRule:
    def test_a_red_run_still_stops_the_ticket_after_a_plan_only_commit(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        E2eMandatoryRun.record(ticket=scene.ticket, head_sha=scene.recorded_head, spec=OTHER_SPEC, result="red")
        assert e2e_finding(scene.ticket).outcome is E2eOutcome.RED

        _one_plan_commit(scene)

        assert e2e_finding(scene.ticket).outcome is E2eOutcome.RED
        assert not scene.review_request()

    def test_a_red_run_is_left_behind_by_a_source_commit_as_before(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        E2eMandatoryRun.record(ticket=scene.ticket, head_sha=scene.recorded_head, spec=OTHER_SPEC, result="red")

        _plan_and_spec_in_one_commit(scene)

        assert e2e_finding(scene.ticket).outcome is E2eOutcome.NO_RUN


@pytest.mark.django_db
class TestAHistoryGitCannotReadLeavesTheRunUncounted:
    def test_a_failing_git_never_carries_a_run_to_a_later_head(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scene = Scene(tmp_path)
        _one_plan_commit(scene)

        def unreadable(**_kwargs: object) -> bool:
            raise OSError

        monkeypatch.setattr("teatree.core.models.plan_only_delta.git.check", unreadable)

        assert not scene.end_of_attempt()
