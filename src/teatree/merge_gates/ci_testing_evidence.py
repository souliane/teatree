"""A front-end ticket with a merge request is tested by the required jobs of the pipeline at its head."""

import logging
from fnmatch import fnmatchcase
from typing import NamedTuple, cast

import httpx

from teatree.agents.result_schema import AgentResult, SingleTestResult
from teatree.backends.gitlab import GitLabCodeHost
from teatree.core.backend_protocols import BackendResolutionError, rollup_query_failed
from teatree.core.deterministic_phases import DeterministicPhaseDeferredError
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import PullRequest, Task, Ticket
from teatree.core.models.own_mr_status import IN_PROGRESS_CI
from teatree.core.review.gitlab_head_pipeline import select_head_pipeline
from teatree.merge_gates.ci_head_pipeline import Job, read_jobs
from teatree.merge_gates.mandatory_e2e_ticket_repos import ticket_is_confined_to
from teatree.seam_default.repos import RepoSpec, declared_repos
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

_NOT_VERIFIED = "NOT VERIFIED"
_SUCCESS = "success"
_MISSING = "missing"
_RED = frozenset({"failed", "canceled"})
_READ_FAILURES = (httpx.HTTPError, BackendResolutionError, KeyError, TypeError, ValueError)


class NotEvidenceError(Exception):
    pass


class Judged(NamedTuple):
    status: str
    test: SingleTestResult

    @staticmethod
    def still_running(judged: "list[Judged]") -> list[SingleTestResult]:
        """The unfinished jobs, while every job not yet green can still turn green; none once one cannot."""
        unfinished = [item for item in judged if item.status != _SUCCESS]
        return [item.test for item in unfinished] if all(item.status in IN_PROGRESS_CI for item in unfinished) else []


def ci_testing_result(task: Task) -> AgentResult | None:
    if normalize_phase(task.phase) != "testing":
        return None
    spec = covering_spec(task.ticket)
    if spec is None:
        return None
    pull_request = task.ticket.pull_requests.live().order_by("-pk").first()
    if pull_request is None:  # no merge request, no pipeline: the slot agent runs the front-end tests and lint
        return None
    try:
        judged = _judge(_head_pipeline_jobs(pull_request, spec.project_path), spec.ci_test_jobs)
    except NotEvidenceError as exc:
        return _not_verified(str(exc))
    except _READ_FAILURES as exc:
        logger.warning("ticket %s: the head pipeline could not be read: %s", task.ticket.pk, exc)
        return _not_verified(f"the forge could not be read ({type(exc).__name__}: {exc})")
    if running := Judged.still_running(judged):
        msg = f"the head pipeline is still running: {_describe(running)}"
        raise DeterministicPhaseDeferredError(msg)
    return _result(judged)


def covering_spec(ticket: Ticket) -> RepoSpec | None:
    return next(
        (
            spec
            for spec in declared_repos().specs
            if spec.ci_test_jobs and ticket_is_confined_to(ticket, spec.project_path)
        ),
        None,
    )


def _head_pipeline_jobs(pull_request: PullRequest, project_path: str) -> tuple[str, int, list[Job]]:
    ref = pr_ref_from_url(pull_request.url)
    if ref is None or ref.host_kind != "gitlab":
        msg = "the ticket's merge request is not a GitLab one, so no GitLab pipeline ran for it"
        raise NotEvidenceError(msg)
    if ref.slug != project_path:
        msg = f"the merge request is in {ref.slug}, not in {project_path}, whose test jobs are required"
        raise NotEvidenceError(msg)
    forge = CodeHostQuery.for_ref(ref)
    backend = forge.backend
    if not isinstance(backend, GitLabCodeHost):
        msg = f"{ref.slug} is not served by the GitLab backend"
        raise NotEvidenceError(msg)
    head = forge.live_head_read()
    if head.unreadable or not head.sha:
        msg = "the forge named no head for the merge request"
        raise NotEvidenceError(msg)
    rollup = backend.fetch_required_checks_rollup(slug=ref.slug, pr_id=ref.pr_id)
    if rollup_query_failed(rollup):
        msg = "the pipelines of the merge request could not be read"
        raise NotEvidenceError(msg)
    pipeline = select_head_pipeline(list(rollup), head.sha, slug=ref.slug, pr_id=ref.pr_id)
    if pipeline is None:
        msg = f"no pipeline ran at {head.sha[:12]}"
        raise NotEvidenceError(msg)
    pipeline_id = int(cast("int | str", pipeline["id"]))
    return head.sha, pipeline_id, read_jobs(backend.client, ref.slug, pipeline_id)


def _judge(read: tuple[str, int, list[Job]], required: tuple[str, ...]) -> list[Judged]:
    head, pipeline_id, jobs = read
    context = f"pipeline {pipeline_id}, {head[:12]}"
    judged: list[Judged] = []
    for pattern in required:
        runs = _latest_runs([job for job in jobs if fnmatchcase(job.name, pattern)])
        if not runs:
            judged.append(Judged(_MISSING, {"name": pattern, "passed": False, "error": "the pipeline has no such job"}))
        judged.extend(Judged(job.status, _test_of(job, context)) for job in runs)
    return judged


def _latest_runs(jobs: list[Job]) -> list[Job]:
    latest: dict[str, Job] = {}
    for job in sorted(jobs, key=lambda job: job.id):
        latest[job.name] = job
    return list(latest.values())


def _test_of(job: Job, context: str) -> SingleTestResult:
    name = f"{job.name} (job {job.id}, {context})"
    if job.status == _SUCCESS:
        return {"name": name, "passed": True}
    return {"name": name, "passed": False, "error": f"job {job.id} is {job.status}"}


def _result(judged: list[Judged]) -> AgentResult:
    red = [item.test for item in judged if item.status in _RED]
    unfinished = [item.test for item in judged if item.status not in _RED | {_SUCCESS}]
    passed = sum(1 for item in judged if item.status == _SUCCESS)
    return {
        "summary": _summary(red, unfinished, passed),
        "tests_run": [item.test for item in judged],
        "tests_passed": passed,
        "tests_failed": len(red),
    }


def _summary(red: list[SingleTestResult], unfinished: list[SingleTestResult], passed: int) -> str:
    if red:
        return f"RED: {_describe(red)}"
    if unfinished:
        return f"{_NOT_VERIFIED}: {_describe(unfinished)}"
    return f"GREEN: all {passed} required jobs succeeded"


def _describe(tests: list[SingleTestResult]) -> str:
    return "; ".join(f"{test.get('name', '')}: {test.get('error', '')}" for test in tests)


def _not_verified(reason: str) -> AgentResult:
    return {"summary": f"{_NOT_VERIFIED}: {reason}", "tests_run": [], "tests_passed": 0, "tests_failed": 0}
