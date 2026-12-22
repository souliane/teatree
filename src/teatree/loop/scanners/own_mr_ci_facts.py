"""What a red own merge request's pipeline says, read once per red head for the fix brief."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, cast
from urllib.parse import urlencode

import httpx

from teatree.agents.data_fence import shown_line
from teatree.backends.gitlab.ci import last_error_line, latest_pipeline, read_failed_tests
from teatree.backends.gitlab.merge_request_approval import open_merge_request_head
from teatree.core.backend_protocols import BackendResolutionError, PipelineRead
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.gitlab_pipeline import GitLabChecks
from teatree.core.models import OwnMrStatus
from teatree.core.review.gitlab_head_pipeline import select_head_pipeline
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

MAX_TESTS_LISTED = 20
# A card's checked fact holds at most 200 characters, its own words included.
ERROR_LINE_CHARS = 160
_FORGE_READ_FAILURES = (
    httpx.HTTPError,
    BackendResolutionError,
    LookupError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)


@dataclass(frozen=True, slots=True)
class RedPipelineFacts:
    pipeline_id: str = ""
    failed_jobs: tuple[str, ...] = ()
    failed_tests: tuple[str, ...] = ()
    target_branch: str = ""
    target_pipeline: str = ""
    not_read: tuple[str, ...] = ()
    error_line: str = ""
    default_branch: str = ""
    default_pipeline: str = ""

    def as_payload(self) -> RawAPIDict:
        return {
            "pipeline_id": self.pipeline_id,
            "failed_jobs": list(self.failed_jobs),
            "failed_tests": list(self.failed_tests),
            "target_branch": self.target_branch,
            "target_pipeline": self.target_pipeline,
            "not_read": list(self.not_read),
            "error_line": self.error_line,
            "default_branch": self.default_branch,
            "default_pipeline": self.default_pipeline,
        }

    @classmethod
    def from_payload(cls, payload: object) -> "RedPipelineFacts":
        if not isinstance(payload, Mapping):
            return cls()
        data = cast("Mapping[str, object]", payload)
        return cls(
            default_branch=str(data.get("default_branch") or ""),
            default_pipeline=str(data.get("default_pipeline") or ""),
            pipeline_id=str(data.get("pipeline_id") or ""),
            failed_jobs=_strings(data.get("failed_jobs")),
            failed_tests=_strings(data.get("failed_tests")),
            target_branch=str(data.get("target_branch") or ""),
            target_pipeline=str(data.get("target_pipeline") or ""),
            not_read=_strings(data.get("not_read")),
            error_line=shown_line(str(data.get("error_line") or ""), ERROR_LINE_CHARS),
        )

    @classmethod
    def last_read(cls, *, url: str, head_sha: str) -> "RedPipelineFacts | None":
        facts = OwnMrStatus.objects.filter(pr_url=url, head_sha=head_sha).values_list("facts", flat=True).first()
        # A tick that saw the head pending recorded its merge state only, which is no pipeline read.
        return cls.from_payload(facts) if isinstance(facts, Mapping) and "failed_jobs" in facts else None

    @classmethod
    def for_signal(cls, payload: Mapping[str, object], *, url: str) -> "RedPipelineFacts | None":
        if carried := payload.get("ci_facts"):
            return cls.from_payload(carried)
        return cls.last_read(url=url, head_sha=str(payload.get("head_sha") or ""))

    def test_names(self) -> str:
        shown = self.failed_tests[:MAX_TESTS_LISTED]
        hidden = len(self.failed_tests) - len(shown)
        return ", ".join(shown) + (f" (+{hidden} more)" if hidden else "")

    @classmethod
    def merge_hold(cls, *, url: str, head_sha: str, checks: GitLabChecks) -> str:
        facts = GitLabRedPipelineReader.read(url=url, head_sha=head_sha, checks=checks)
        tests = facts.test_names() or ("unverified" if facts.not_read else "none reported")
        default = f"default branch {facts.default_branch or 'unknown'}: {facts.default_pipeline or 'unreadable'}"
        return "; ".join((f"failed tests: {tests}", default, *facts.not_read))

    def brief(self, *, head_sha: str) -> str:
        tests = self.test_names()
        target = f"{self.target_branch} " if self.target_branch else "the target branch "
        parts = [
            f"pipeline {self.pipeline_id}" if self.pipeline_id else "",
            f"failed required jobs: {'; '.join(self.failed_jobs)}" if self.failed_jobs else "",
            f"last error line: {self.error_line}" if self.error_line else "",
            f"failed tests: {tests}" if tests else "",
            f"{target}latest pipeline: {self.target_pipeline}" if self.target_pipeline else "",
            *(f"not read: {reason}" for reason in self.not_read),
        ]
        body = "; ".join(part for part in parts if part)
        return f"CI facts at head {head_sha[:12] or 'unknown'}: {body or 'not read'}."


def _strings(value: object) -> tuple[str, ...]:
    return tuple(str(item) for item in value) if isinstance(value, list | tuple) else ()


class RedPipelineReader(Protocol):
    def read(self, *, url: str, head_sha: str) -> RedPipelineFacts: ...


class ForgeReads(Protocol):
    def resolve_project(self, repo_path: str) -> "ProjectLike | None": ...

    def get_json(self, path: str) -> object: ...

    def get_json_paginated(self, path: str) -> list[dict[str, object]]: ...

    def get_text(self, path: str) -> str: ...


class ProjectLike(Protocol):
    project_id: int
    default_branch: str


def _gitlab_reads(url: str) -> ForgeReads | None:
    ref = pr_ref_from_url(url)
    if ref is None or ref.host_kind != "gitlab":
        return None
    return cast("ForgeReads", getattr(CodeHostQuery.for_ref(ref).backend, "client", None))


@dataclass(slots=True)
class GitLabRedPipelineReader:
    """Reads the head pipeline's failed required jobs, failed tests and the latest target and default pipelines.

    Every sub-read stands alone: one that fails is named under ``not_read`` and the rest are kept,
    so a half-readable pipeline still gives the fix agent what the forge did answer.
    """

    @staticmethod
    def read(*, url: str, head_sha: str, checks: GitLabChecks | None = None) -> RedPipelineFacts:
        ref = pr_ref_from_url(url)
        try:
            reads = _gitlab_reads(url)
        except _FORGE_READ_FAILURES as exc:
            logger.warning("own_mr_ci_facts: no forge client for %s: %s", url, exc)
            return RedPipelineFacts(not_read=(f"no forge client ({type(exc).__name__})",))
        if reads is None or ref is None:
            return RedPipelineFacts(not_read=("only GitLab merge requests are read",))
        return _read_pipeline(reads, slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha, checks=checks)


def _selected_pipeline(
    mr: RawAPIDict, *, slug: str, pr_id: int, head_sha: str, checks: GitLabChecks | None
) -> tuple[str, str]:
    """The id of the pipeline the merge gate judges, or ``""`` and why it could not be told."""
    pipeline = (
        checks.pipeline
        if checks is not None
        else select_head_pipeline([mr.get("head_pipeline")], head_sha, slug=slug, pr_id=pr_id)
    )
    identifier = pipeline.get("id") if pipeline is not None else None
    if type(identifier) is int and identifier > 0:
        return str(identifier), ""
    if checks is not None:
        return "", "the merge gate could not identify the selected pipeline"
    if not mr.get("head_pipeline"):
        return "", "the merge request carries no head pipeline"
    return "", "no verified pipeline for this head"


def _read_pipeline(
    reads: ForgeReads, *, slug: str, pr_id: int, head_sha: str, checks: GitLabChecks | None
) -> RedPipelineFacts:
    try:
        project = reads.resolve_project(slug)
        if project is None:
            return RedPipelineFacts(not_read=(f"project {slug} not found",))
        merge_request = reads.get_json(f"projects/{project.project_id}/merge_requests/{pr_id}")
    except _FORGE_READ_FAILURES as exc:
        return RedPipelineFacts(not_read=(f"merge request unreadable ({type(exc).__name__})",))
    mr = cast("RawAPIDict", merge_request) if isinstance(merge_request, dict) else {}
    target = str(mr.get("target_branch") or "")
    live = open_merge_request_head(mr)
    if not live or not head_sha:
        return RedPipelineFacts(not_read=("the open merge request head is unreadable",))
    if live != head_sha:
        return RedPipelineFacts(not_read=(f"the head moved to {live[:12]}",))
    pipeline_id, unidentified = _selected_pipeline(mr, slug=slug, pr_id=pr_id, head_sha=head_sha, checks=checks)
    not_read = [unidentified] if unidentified else []
    base = f"projects/{project.project_id}"
    jobs = _failed_jobs(reads, base, pipeline_id, not_read) if pipeline_id else ()
    tests = read_failed_tests(reads, base, pipeline_id) if pipeline_id else PipelineRead()
    if tests.unreadable_reason:
        not_read.append(tests.unreadable_reason)
    error_line = _error_line(reads, base, jobs[0], not_read) if jobs else ""
    target_pipeline = _target_pipeline(reads, base, target, not_read) if target else ""
    default = project.default_branch
    default_pipeline = target_pipeline if default == target else ""
    if default and default != target:
        default_pipeline = _target_pipeline(reads, base, default, not_read)
    return RedPipelineFacts(
        default_branch=default,
        default_pipeline=default_pipeline,
        pipeline_id=pipeline_id,
        failed_jobs=jobs,
        failed_tests=tests.findings,
        target_branch=target,
        target_pipeline=target_pipeline,
        not_read=tuple(not_read),
        error_line=error_line,
    )


def _failed_jobs(reads: ForgeReads, base: str, pipeline_id: str, not_read: list[str]) -> tuple[str, ...]:
    try:
        jobs = reads.get_json_paginated(f"{base}/pipelines/{pipeline_id}/jobs?{urlencode({'per_page': 100})}")
    except _FORGE_READ_FAILURES as exc:
        not_read.append(f"jobs unreadable ({type(exc).__name__})")
        return ()
    rows = [job for job in jobs if isinstance(job, dict) and isinstance(job.get("status"), str)]
    if len(rows) != len(jobs):
        not_read.append("jobs unreadable (malformed job row)")
    return tuple(
        f"{job.get('id')} {job.get('name')}"
        for job in rows
        if job["status"] == "failed" and not job.get("allow_failure")
    )


def _error_line(reads: ForgeReads, base: str, job: str, not_read: list[str]) -> str:
    try:
        return shown_line(
            last_error_line(reads.get_text(f"{base}/jobs/{job.split(maxsplit=1)[0]}/trace")), ERROR_LINE_CHARS
        )
    except _FORGE_READ_FAILURES as exc:
        not_read.append(f"job log unreadable ({type(exc).__name__})")
        return ""


def _target_pipeline(reads: ForgeReads, base: str, target: str, not_read: list[str]) -> str:
    try:
        latest = latest_pipeline(reads, base, target)
    except _FORGE_READ_FAILURES as exc:
        not_read.append(f"{target} pipeline unreadable ({type(exc).__name__})")
        return ""
    if latest is None:
        not_read.append(f"{target} has no pipeline")
        return "no pipeline"
    status = latest.get("status")
    if isinstance(status, str) and status.strip():
        return status
    not_read.append(f"{target} pipeline status unreadable")
    return ""
