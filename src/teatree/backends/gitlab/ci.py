"""GitLab CI backend — fetch pipeline errors, test reports, trigger builds."""

import dataclasses
import re
from collections import Counter
from collections.abc import Mapping
from typing import Protocol, cast
from urllib.parse import urlencode

import httpx

from teatree.backends.forge_pool import client_for_url
from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.backend_protocols import BackendResolutionError, PipelineRead

#: GitLab's JUnit case statuses that failed the job: an ``error`` is a test that raised outside its assertions.
_FAILED_CASE_STATUSES = frozenset({"failed", "error"})
_CASE_STATUSES = _FAILED_CASE_STATUSES | {"success", "skipped"}
#: Only a pipeline the commit itself triggered judges it: the scheduled eval lanes run on ``ref=main`` too,
#: and reading one of their failures as a red main is a refusal that never clears.
PUSH_SOURCE = "push"
GATING_PIPELINE_SOURCES = frozenset({PUSH_SOURCE, "merge_request_event"})


class JsonReads(Protocol):
    def get_json(self, path: str, /) -> object: ...


def latest_pipeline(reads: JsonReads, project_path: str, ref: str, *, source: str = "") -> Mapping[str, object] | None:
    query: dict[str, str | int] = {"ref": ref, "per_page": 1}
    if source:
        query["source"] = source
    latest = reads.get_json(f"{project_path}/pipelines?{urlencode(query)}")
    if isinstance(latest, list):
        if not latest:
            return None
        if isinstance(row := latest[0], Mapping) and row.get("ref") == ref:
            return row
    msg = f"{ref} pipeline listing is unreadable"
    raise ValueError(msg)


def _counts_match(report: Mapping[str, object], counts: Counter[str]) -> bool:
    observed = {f"{status}_count": counts[status] for status in _CASE_STATUSES}
    observed["total_count"] = counts.total()
    return all(
        key not in report or (type(report[key]) is int and report[key] == count) for key, count in observed.items()
    )


def _suite_cases(suite: object, findings: list[str], total: Counter[str]) -> bool:
    if not isinstance(suite, Mapping) or not isinstance(cases := suite.get("test_cases"), list):
        return False
    counts: Counter[str] = Counter()
    complete = True
    for case in cases:
        status = case.get("status") if isinstance(case, Mapping) else None
        if not isinstance(status, str) or status not in _CASE_STATUSES:
            complete = False
            continue
        counts[status] += 1
        if status in _FAILED_CASE_STATUSES:
            name = case.get("name")
            if not isinstance(name, str) or not name.strip():
                complete = False
                continue
            classname = case.get("classname")
            if classname is not None and not isinstance(classname, str):
                classname, complete = "", False
            findings.append(f"{classname}::{name}" if classname else name)
    total.update(counts)
    return complete and _counts_match(suite, counts)


def read_failed_tests(reads: JsonReads, project_path: str, pipeline_id: str) -> PipelineRead:
    """Compare case evidence with the advertised GitLab report totals, retaining named failures on partial reads."""
    try:
        report = reads.get_json(f"{project_path}/pipelines/{pipeline_id}/test_report")
    except (httpx.HTTPError, BackendResolutionError, LookupError, OSError, RuntimeError, ValueError) as exc:
        return PipelineRead(unreadable_reason=f"test report unreadable ({type(exc).__name__})")
    if not isinstance(report, Mapping):
        return PipelineRead(unreadable_reason=f"pipeline {pipeline_id}'s test report is not a JSON object")
    suites = report.get("test_suites")
    if suites is None or suites == []:
        return PipelineRead(unreadable_reason=f"pipeline {pipeline_id} published no test report")
    total: Counter[str] = Counter()
    findings: list[str] = []
    complete = isinstance(suites, list)
    if isinstance(suites, list):
        for suite in suites:
            if not _suite_cases(suite, findings, total):
                complete = False
    reason = ""
    if not complete or not _counts_match(report, total):
        reason = f"pipeline {pipeline_id} returned an incomplete test report"
    return PipelineRead(findings=tuple(findings), unreadable_reason=reason)


@dataclasses.dataclass(frozen=True)
class JobTrace:
    """One job's log, or why it could not be read.

    A failed job whose trace is unreadable (an expired artifact, a token without
    ``read_build``, a transport blip) must still appear in the error list: an
    absent entry reads to the debug lane as "this pipeline has no failures to act
    on", which is the opposite of what happened.
    """

    text: str = ""
    unreadable_reason: str = ""

    @property
    def ok(self) -> bool:
        return not self.unreadable_reason


class GitLabCIService:
    def __init__(self, client: GitLabAPI | None = None) -> None:
        self._client = client or GitLabAPI()

    def fetch_pipeline_errors(self, *, project: str, ref: str) -> PipelineRead:
        project_info = self._client.resolve_project(project)
        if project_info is None:
            return PipelineRead(unreadable_reason=f"could not resolve project: {project}")

        pipeline = self._latest_pipeline(project_info.project_id, ref)
        if pipeline is None:
            return PipelineRead(unreadable_reason=f"no pipeline found for ref: {ref}")

        pipeline_id = int(cast("int | str", pipeline["id"]))
        jobs = self._client.get_json_paginated(
            f"projects/{project_info.project_id}/pipelines/{pipeline_id}/jobs?per_page=100"
        )

        errors: list[str] = []
        for job in jobs:
            if job.get("status") != "failed":
                continue
            job_id = int(cast("int | str", job["id"]))
            name = job.get("name", job_id)
            trace = self._get_job_trace(project_info.project_id, job_id)
            if trace.ok:
                errors.append(f"Job {name} failed:\n{_extract_error_tail(trace.text)}")
            else:
                errors.append(f"Job {name} failed: trace unreadable ({trace.unreadable_reason})")
        return PipelineRead(findings=tuple(errors))

    def fetch_failed_tests(self, *, project: str, ref: str) -> PipelineRead:
        project_info = self._client.resolve_project(project)
        if project_info is None:
            return PipelineRead(unreadable_reason=f"could not resolve project: {project}")

        pipeline = self._latest_pipeline(project_info.project_id, ref)
        if pipeline is None:
            return PipelineRead(unreadable_reason=f"no pipeline found for ref: {ref}")

        pipeline_id = int(cast("int | str", pipeline["id"]))
        return read_failed_tests(self._client, f"projects/{project_info.project_id}", str(pipeline_id))

    def cancel_pipelines(self, *, project: str, ref: str) -> list[int]:
        project_info = self._client.resolve_project(project)
        if project_info is None:
            return []
        return self._client.cancel_pipelines(project_info.project_id, ref)

    def trigger_pipeline(
        self,
        *,
        project: str,
        ref: str,
        variables: dict[str, str] | None = None,
    ) -> dict[str, object]:
        project_info = self._client.resolve_project(project)
        if project_info is None:
            return {"error": f"Could not resolve project: {project}"}

        payload: dict[str, object] = {"ref": ref}
        if variables:
            payload["variables"] = [{"key": k, "value": v, "variable_type": "env_var"} for k, v in variables.items()]

        result = self._client.post_json(
            f"projects/{project_info.project_id}/pipeline",
            payload,
        )
        return result or {}

    def quality_check(self, *, project: str, ref: str) -> dict[str, object]:
        project_info = self._client.resolve_project(project)
        if project_info is None:
            return {"error": f"Could not resolve project: {project}"}

        pipeline = self._latest_pipeline(project_info.project_id, ref)
        if pipeline is None:
            return {"error": f"No pipeline found for ref: {ref}"}

        pipeline_id = int(cast("int | str", pipeline["id"]))
        report = self._client.get_json(f"projects/{project_info.project_id}/pipelines/{pipeline_id}/test_report")
        if not isinstance(report, dict):
            return {"pipeline_id": pipeline_id, "status": pipeline.get("status")}

        return {
            "pipeline_id": pipeline_id,
            "status": pipeline.get("status"),
            "total_count": report.get("total_count", 0),
            "success_count": report.get("success_count", 0),
            "failed_count": report.get("failed_count", 0),
            "error_count": report.get("error_count", 0),
        }

    def _latest_pipeline(self, project_id: int, ref: str) -> Mapping[str, object] | None:
        return latest_pipeline(self._client, f"projects/{project_id}", ref)

    def _get_job_trace(self, project_id: int, job_id: int) -> JobTrace:
        if not self._client.token:
            return JobTrace(unreadable_reason="no GitLab token resolved")
        try:
            url = f"{self._client.base_url}/projects/{project_id}/jobs/{job_id}/trace"
            response = client_for_url(url).get(url, headers={"PRIVATE-TOKEN": self._client.token}, timeout=15.0)
        except httpx.HTTPError as exc:
            return JobTrace(unreadable_reason=f"{type(exc).__name__}: {exc}")
        if response.is_success:
            return JobTrace(text=response.text)
        return JobTrace(unreadable_reason=f"HTTP {response.status_code}")


_ERROR_LINE = re.compile(r"(FAILED|ERROR|error:|Error:|assert|AssertionError|raise )")


def last_error_line(trace: str) -> str:
    """The trace's last line that reads as an error, else its last non-blank line."""
    lines = [line.strip() for line in trace.splitlines() if line.strip()]
    return next((line for line in reversed(lines) if _ERROR_LINE.search(line)), lines[-1] if lines else "")


def _extract_error_tail(trace: str, *, max_lines: int = 50) -> str:
    lines = trace.splitlines()
    error_lines: list[str] = []
    in_error = False
    for line in lines:
        if _ERROR_LINE.search(line):
            in_error = True
        if in_error:
            error_lines.append(line)
            if len(error_lines) >= max_lines:
                break
    if error_lines:
        return "\n".join(error_lines)
    return "\n".join(lines[-max_lines:])
