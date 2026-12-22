"""A frontend ticket's testing phase takes the head pipeline's required jobs as its test evidence.

Every case runs the phase through ``run_deterministic_phase`` on real rows with only the forge's HTTP verbs
faked, then reads the ticket's state and the attempt it recorded. The controls are the tickets and phases the
hook must leave to the agent: a pass that reached every ticket would fail them.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from teatree.core.deterministic_phases import run_deterministic_phase
from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX, CHECKOUT_PARKED_PREFIX
from teatree.core.tasks import execute_task
from teatree.types import RawAPIDict
from tests._frontend_pipeline_kit import (
    CLIENT,
    CLIENT_ISSUE,
    CLIENT_MR,
    CLIENT_MR_IID,
    HEAD,
    OLDER_HEAD,
    PIPELINE_ID,
    REQUIRED,
    FrontendForge,
    client_forge,
    pipeline,
    task_to_test,
    with_status,
)

pytestmark = pytest.mark.usefixtures("factory_scene")

FACTORY_ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/701"
NOT_VERIFIED = "NOT VERIFIED"
NOT_A_GITLAB_MERGE_REQUEST = "the ticket's merge request is not a GitLab one, so no GitLab pipeline ran for it"
OTHER_PROJECT = "example-group/example-product"


def _run(task: Task, forge: FrontendForge | None = None) -> tuple[dict[str, str] | None, FrontendForge]:
    with client_forge(forge) as served:
        return run_deterministic_phase(task), served


def _attempt(task: Task) -> TaskAttempt:
    return task.attempts.get()


def _state(task: Task) -> str:
    task.ticket.refresh_from_db()
    return task.ticket.state


def _forge_with_jobs(rows: list[RawAPIDict]) -> FrontendForge:
    return FrontendForge(jobs={PIPELINE_ID: rows})


@pytest.mark.django_db
class TestAGreenHeadPipelineIsTheTestEvidence:
    def test_the_ticket_is_tested_and_the_attempt_names_each_job_its_id_and_the_head(self) -> None:
        task = task_to_test()

        outcome, _forge = _run(task)

        assert outcome == {"exit_code": "0", "attempt_id": str(_attempt(task).pk)}
        assert _state(task) == Ticket.State.TESTED
        assert task.ticket.extra["tests_passed"] is True
        result = _attempt(task).result
        assert result["tests_run"] == [
            {"name": f"{job['name']} (job {job['id']}, pipeline {PIPELINE_ID}, {HEAD[:12]})", "passed": True}
            for job in REQUIRED
        ]
        assert result["tests_passed"] == len(REQUIRED)
        assert result["tests_failed"] == 0

    def test_a_retried_job_is_judged_by_its_latest_run(self) -> None:
        retried = [{"id": 5, "name": "lint", "status": "failed"}, *REQUIRED]
        task = task_to_test()

        _run(task, _forge_with_jobs(retried))

        assert _state(task) == Ticket.State.TESTED

    def test_a_job_the_pipeline_runs_beyond_the_required_ones_is_not_judged(self) -> None:
        extra = [*REQUIRED, {"id": 90, "name": "e2e:client:smoke", "status": "failed"}]
        task = task_to_test()

        _run(task, _forge_with_jobs(extra))

        assert _state(task) == Ticket.State.TESTED


@pytest.mark.django_db
class TestARedJobFailsTheTestingPhaseNamingTheJob:
    @pytest.mark.parametrize("status", ["failed", "canceled"])
    def test_the_job_is_named_with_its_id_and_the_ticket_stays_coded(self, status: str) -> None:
        task = task_to_test()

        _run(task, _forge_with_jobs(with_status("lint", status)))

        assert _state(task) == Ticket.State.CODED
        result = _attempt(task).result
        assert result["tests_failed"] == 1
        assert "lint" in result["summary"]
        assert "job 12" in result["summary"]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "tests_failed is 1" in task.failure_reason
        assert list(Task.objects.filter(ticket=task.ticket)) == [task]
        assert not DeferredQuestion.objects.exists()

    def test_a_red_job_outranks_a_job_still_running(self) -> None:
        rows = [
            {**job, "status": {"unit": "running", "build:base": "failed"}.get(job["name"], "success")}
            for job in REQUIRED
        ]
        task = task_to_test()

        _run(task, _forge_with_jobs(rows))

        assert _attempt(task).result["summary"].startswith("RED")
        assert "build:base" in _attempt(task).result["summary"]


@pytest.mark.django_db
class TestAPipelineStillRunningDefersTheTestingPhase:
    @pytest.mark.parametrize("status", ["running", "pending", "created", "waiting_for_resource"])
    def test_the_task_waits_unfailed_and_is_judged_once_the_pipeline_finished(self, status: str) -> None:
        task = task_to_test()

        outcome, _forge = _run(task, _forge_with_jobs(with_status("unit", status)))

        task.refresh_from_db()
        assert outcome is not None
        assert "skipped" in outcome
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert task.not_before > timezone.now()
        assert [attempt.error.startswith(ADMISSION_HELD_PREFIX) for attempt in task.attempts.all()] == [True]
        assert "unit" in task.attempts.get().error
        assert _state(task) == Ticket.State.CODED
        assert not DeferredQuestion.objects.exists()

        Task.objects.filter(pk=task.pk).update(not_before=timezone.now())
        with client_forge(), patch("teatree.core.agent_runner.get_agent_runner") as agent:
            execute_task.func(task.pk, task.phase)

        agent.assert_not_called()
        assert _state(task) == Ticket.State.TESTED

    def test_an_old_task_waits_on_its_first_running_pipeline(self) -> None:
        task = task_to_test()
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(days=3))

        outcome, _forge = _run(task, _forge_with_jobs(with_status("unit", "created")))

        task.refresh_from_db()
        assert outcome is not None
        assert "skipped" in outcome
        assert task.status == Task.Status.PENDING

    def test_a_pipeline_still_running_twelve_hours_after_the_first_wait_fails_the_task(self) -> None:
        task = task_to_test()
        running = _forge_with_jobs(with_status("unit", "created"))
        _run(task, running)
        long_ago = timezone.now() - timedelta(hours=13)
        task.attempts.update(started_at=long_ago, ended_at=long_ago)
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now())
        task.refresh_from_db()

        outcome, _forge = _run(task, _forge_with_jobs(with_status("unit", "created")))

        task.refresh_from_db()
        assert outcome is not None
        assert outcome["exit_code"] == "1"
        assert task.status == Task.Status.FAILED
        assert "still so 12 hours after it first waited" in task.failure_reason
        assert "unit" in task.failure_reason
        assert _state(task) == Ticket.State.CODED

    def test_the_wait_is_bounded_when_another_park_was_the_newest_attempt(self) -> None:
        task = task_to_test()
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=1, error=f"{CHECKOUT_PARKED_PREFIX}a held checkout"
        )
        _run(task, _forge_with_jobs(with_status("unit", "created")))
        long_ago = timezone.now() - timedelta(hours=13)
        task.attempts.update(started_at=long_ago, ended_at=long_ago)
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now())
        task.refresh_from_db()

        _run(task, _forge_with_jobs(with_status("unit", "created")))

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "still so 12 hours after it first waited" in task.failure_reason

    def test_a_running_job_beside_a_manual_one_is_judged_now(self) -> None:
        rows = [
            {**job, "status": {"unit": "running", "build:base": "manual"}.get(job["name"], "success")}
            for job in REQUIRED
        ]
        task = task_to_test()

        _run(task, _forge_with_jobs(rows))

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert _state(task) == Ticket.State.CODED


SHARDED = (
    *({"id": 20 + shard, "name": f"unit {shard}/3", "status": "success"} for shard in range(1, 4)),
    *({"id": 30 + shard, "name": f"lint {shard}/2", "status": "success"} for shard in range(1, 3)),
    {"id": 13, "name": "build:app", "status": "success"},
)


@pytest.mark.django_db
class TestShardedRequiredJobsAreJudgedShardByShard:
    def test_every_green_shard_is_the_test_evidence(self) -> None:
        task = task_to_test()

        _run(task, _forge_with_jobs([dict(job) for job in SHARDED]))

        assert _state(task) == Ticket.State.TESTED
        assert _attempt(task).result["tests_passed"] == len(SHARDED)

    def test_one_red_shard_keeps_the_ticket_coded_and_names_it(self) -> None:
        rows = [{**job, "status": "failed"} if job["name"] == "unit 2/3" else dict(job) for job in SHARDED]
        task = task_to_test()

        _run(task, _forge_with_jobs(rows))

        assert _state(task) == Ticket.State.CODED
        assert "unit 2/3" in _attempt(task).result["summary"]


@pytest.mark.django_db
class TestEvidenceThatIsNotEvidenceNeverRecordsAPass:
    def test_a_pipeline_for_another_sha_is_not_evidence(self) -> None:
        forge = FrontendForge(pipelines=[pipeline(PIPELINE_ID, OLDER_HEAD)])
        task = task_to_test()

        _run(task, forge)

        assert _state(task) == Ticket.State.CODED
        assert _attempt(task).result["summary"].startswith(NOT_VERIFIED)
        assert HEAD[:12] in _attempt(task).result["summary"]

    @pytest.mark.parametrize("status", ["manual", "skipped"])
    def test_a_required_job_that_has_not_succeeded_is_not_evidence(self, status: str) -> None:
        task = task_to_test()

        _run(task, _forge_with_jobs(with_status("unit", status)))

        assert _state(task) == Ticket.State.CODED
        assert _attempt(task).result["summary"].startswith(NOT_VERIFIED)
        assert _attempt(task).result["tests_failed"] == 0

    @pytest.mark.parametrize("absent", ["lint", "build:"], ids=["an exact job", "every job of a pattern"])
    def test_a_required_job_the_pipeline_lacks_is_not_evidence(self, absent: str) -> None:
        rows = [job for job in REQUIRED if not job["name"].startswith(absent)]
        task = task_to_test()

        _run(task, _forge_with_jobs(rows))

        assert _state(task) == Ticket.State.CODED
        assert _attempt(task).result["summary"].startswith(NOT_VERIFIED)

    @pytest.mark.parametrize(
        "broken_route", ["merge_requests/9001", "/pipelines", "/jobs"], ids=["head", "pipelines", "jobs"]
    )
    def test_a_forge_read_that_fails_is_not_evidence(self, broken_route: str) -> None:
        forge = FrontendForge(broken_route=broken_route)
        task = task_to_test()

        outcome, _forge = _run(task, forge)

        assert outcome is not None
        assert _state(task) == Ticket.State.CODED
        assert _attempt(task).result["summary"].startswith(NOT_VERIFIED)

    def test_a_merge_request_of_another_project_with_the_same_job_names_is_not_evidence(self) -> None:
        forge = FrontendForge(project=OTHER_PROJECT)
        task = task_to_test(merge_request=f"https://gitlab.com/{OTHER_PROJECT}/-/merge_requests/{CLIENT_MR_IID}")

        _run(task, forge)

        assert _state(task) == Ticket.State.CODED
        summary = _attempt(task).result["summary"]
        assert summary.startswith(NOT_VERIFIED)
        assert OTHER_PROJECT in summary
        assert CLIENT in summary
        assert forge.requests == []

    def test_a_github_pull_request_is_not_evidence(self) -> None:
        task = task_to_test(merge_request=f"https://github.com/{CLIENT}/pull/{CLIENT_MR_IID}")

        _outcome, forge = _run(task)

        assert _state(task) == Ticket.State.CODED
        assert _attempt(task).result["summary"] == f"{NOT_VERIFIED}: {NOT_A_GITLAB_MERGE_REQUEST}"
        assert forge.requests == []


@pytest.mark.django_db
class TestTheAgentKeepsEveryTicketAndPhaseThePipelineDoesNotCover:
    @pytest.mark.parametrize(
        ("issue_url", "worktree_repos"),
        [
            (FACTORY_ISSUE, ()),
            (CLIENT_ISSUE, ("example-product",)),
            (FACTORY_ISSUE, ("example-factory", "example-client")),
            (CLIENT_ISSUE, ("a-repo-the-overlay-does-not-know",)),
        ],
        ids=[
            "factory ticket",
            "frontend beside the backend",
            "factory beside the frontend",
            "frontend beside an unknown repo",
        ],
    )
    def test_a_ticket_beyond_the_frontend_is_left_to_the_agent(
        self, issue_url: str, worktree_repos: tuple[str, ...]
    ) -> None:
        task = task_to_test(issue_url=issue_url, worktree_repos=worktree_repos)

        outcome, forge = _run(task)

        assert outcome is None
        assert forge.requests == []
        assert task.attempts.count() == 0

    @pytest.mark.parametrize("state", [None, PullRequest.State.MERGED, PullRequest.State.CLOSED])
    def test_a_frontend_ticket_with_no_live_merge_request_is_left_to_the_agent(
        self, state: PullRequest.State | None
    ) -> None:
        task = task_to_test(merge_request=None)
        if state:
            PullRequest.objects.create(
                ticket=task.ticket, overlay="t3-teatree", url=CLIENT_MR, repo=CLIENT, state=state
            )

        outcome, forge = _run(task)

        assert outcome is None
        assert forge.requests == []
        assert task.attempts.count() == 0

    def test_another_phase_of_a_frontend_ticket_is_left_to_the_agent(self) -> None:
        task = task_to_test()
        task.phase = "coding"

        outcome, forge = _run(task)

        assert outcome is None
        assert forge.requests == []

    def test_a_frontend_ticket_with_a_worktree_in_the_frontend_is_covered(self) -> None:
        task = task_to_test(issue_url="", worktree_repos=(CLIENT,))

        _run(task)

        assert _state(task) == Ticket.State.TESTED


@pytest.mark.django_db
class TestTheWorkerAsksTheSlotAgentOnlyWhileNoMergeRequestHasAPipeline:
    @pytest.mark.parametrize(
        ("merge_request", "agent_calls", "state"),
        [(None, 1, Ticket.State.CODED), (CLIENT_MR, 0, Ticket.State.TESTED)],
        ids=["no merge request: the agent tests", "a merge request: the head pipeline tests"],
    )
    def test_the_worker_dispatches_the_testing_phase(
        self, merge_request: str | None, agent_calls: int, state: str
    ) -> None:
        task = task_to_test(merge_request=merge_request)
        agent = MagicMock(return_value=MagicMock(pk=1, exit_code=0, result={}))

        with client_forge(), patch("teatree.core.agent_runner.get_agent_runner", return_value=agent):
            execute_task.func(task.pk, task.phase)

        assert agent.call_count == agent_calls
        assert _state(task) == state
