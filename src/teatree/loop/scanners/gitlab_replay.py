"""The GitLab replay driver: it lists what changed in a project since its cursor and hands each change to ``ingest``.

It is the fallback for a webhook outage or a time the factory was down, and it decides nothing: each change is mapped
to the payload its webhook would have delivered, so a delivery and a replay of one change share an idempotency key and
make one row, and the reactions decide. Each project keeps its cursor if a listing is incomplete, so the next run
can recover the missing pages.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from urllib.parse import urlencode

from django.utils import timezone

from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.backends.gitlab.replay_pipelines import PipelineReplayApi, changed_merge_request_pipelines
from teatree.core.intake.forge_ingest_counting import count_ingest
from teatree.core.models.incoming_event import IncomingEvent
from teatree.core.models.replay_cursor import ReplayCursor
from teatree.core.views._gitlab_poll_payload import (
    issue_payload,
    job_payload,
    merge_request_payload,
    note_payload,
    pipeline_payload,
    push_payload,
)
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import ingest
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.replay_driver import FIRST_LOOKBACK, FIRST_REACH, OVERLAP, PAGE, Replayed, replay_each
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

FAMILY = ReplayCursor.MERGE_REQUESTS
_ACTION_BY_STATE = {"merged": "merge", "closed": "close"}


class ReplayApi(PipelineReplayApi, Protocol):
    def resolve_project(self, repo_path: str) -> ProjectInfo | None: ...


def _changed_items(api: ReplayApi, project_id: int, collection: str, since: datetime) -> list[RawAPIDict]:
    query = urlencode(
        {"state": "all", "updated_after": since.isoformat(), "order_by": "updated_at", "sort": "asc", "per_page": PAGE}
    )
    return api.get_json_paginated(f"projects/{project_id}/{collection}?{query}", require_list=True)


def _action_of(merge_request: RawAPIDict) -> str:
    state = str(merge_request.get("state") or "")
    if state in _ACTION_BY_STATE:
        return _ACTION_BY_STATE[state]
    return "open" if merge_request.get("created_at") == merge_request.get("updated_at") else "update"


def _changed_since(change: RawAPIDict, since: datetime) -> bool:
    updated = change.get("updated_at")
    return not isinstance(updated, str) or datetime.fromisoformat(updated) >= since


@dataclass(slots=True)
class GitLabReplayScanner:
    """Replay the merge requests, pipelines, notes and pushes that changed in each project since its cursor."""

    projects: Callable[[], Mapping[str, datetime | None]]
    api: ReplayApi | None = None
    name: str = "gitlab_replay"

    def scan(self) -> list[ScanSignal]:
        projects = self.projects()
        replay_each(self.name, projects, lambda slug: self.replay_project(slug, followed_since=projects[slug]))
        return []

    def replay_project(
        self, slug: str, *, since: datetime | None = None, followed_since: datetime | None = None
    ) -> Replayed:
        """Replay from *since*, else the cursor, else *followed_since*; the cursor moves after the whole listing."""
        api = self.api or GitLabAPI()
        if (info := api.resolve_project(slug)) is None:
            return Replayed()
        started = timezone.now()
        cursor = ReplayCursor.objects.read_until(project=slug, family=FAMILY)
        first = max(followed_since, started - FIRST_REACH) if followed_since else started - FIRST_LOOKBACK
        from_when = since or cursor or first
        project: RawAPIDict = {"id": info.project_id, "path_with_namespace": info.path_with_namespace}
        replayed = Replayed()
        for merge_request in _changed_items(api, info.project_id, "merge_requests", from_when):
            iid = merge_request.get("iid")
            if type(iid) is not int:
                continue
            replayed += _ingest(merge_request_payload(project, merge_request, action=_action_of(merge_request)))
            notes = api.get_json_paginated(
                f"projects/{info.project_id}/merge_requests/{iid}/notes?sort=asc", require_list=True
            )
            for note in notes:
                if not note.get("system") and _changed_since(note, from_when):
                    replayed += _ingest(note_payload(project, note, merge_request=merge_request))
        for pipeline, merge_request, source_sha in changed_merge_request_pipelines(api, info.project_id, from_when):
            replayed += _ingest(pipeline_payload(project, pipeline, merge_request=merge_request, source_sha=source_sha))
        replayed += self._replay_default_branch(api, info, project, from_when)
        ReplayCursor.objects.advance(project=slug, family=FAMILY, to=started - OVERLAP)
        return replayed

    @staticmethod
    def _replay_default_branch(api: ReplayApi, info: ProjectInfo, project: RawAPIDict, since: datetime) -> Replayed:
        """The newest commit the default branch gained since *since*, as the push a webhook would have delivered."""
        query = urlencode({"ref_name": info.default_branch, "since": since.isoformat(), "per_page": PAGE})
        commits = api.get_json_paginated(f"projects/{info.project_id}/repository/commits?{query}", require_list=True)
        if not commits or not isinstance(head := commits[0].get("id"), str):
            return Replayed()
        return _ingest(push_payload(project, ref=f"refs/heads/{info.default_branch}", after=head), delivery_id=head)


ISSUE_FAMILY = ReplayCursor.ISSUES


@dataclass(slots=True)
class GitLabIssueReplayScanner:
    """Replay the issues that changed in each followed project since its cursor, as their issue events."""

    projects: Callable[[], Mapping[str, datetime | None]]
    api: ReplayApi | None = None
    name: str = "gitlab_issue_replay"

    def scan(self) -> list[ScanSignal]:
        replay_each(self.name, self.projects(), self.replay_project)
        return []

    def replay_project(self, slug: str, *, since: datetime | None = None) -> Replayed:
        api = self.api or GitLabAPI()
        if (info := api.resolve_project(slug)) is None:
            return Replayed()
        started = timezone.now()
        from_when = (
            since or ReplayCursor.objects.read_until(project=slug, family=ISSUE_FAMILY) or started - FIRST_LOOKBACK
        )
        project: RawAPIDict = {"id": info.project_id, "path_with_namespace": info.path_with_namespace}
        replayed = Replayed()
        for issue in _changed_items(api, info.project_id, "issues", from_when):
            replayed += _ingest(issue_payload(project, issue, action=_action_of(issue)))
        ReplayCursor.objects.advance(project=slug, family=ISSUE_FAMILY, to=started - OVERLAP)
        return replayed


JOB_FAMILY = ReplayCursor.JOBS


@dataclass(slots=True)
class GitLabJobReplayScanner:
    """Replay the finished default-branch runs of the jobs an overlay follows, each project from its own cursor."""

    #: Per project, the job names whose finished runs on the default branch are replayed.
    jobs: Callable[[], Mapping[str, frozenset[str]]]
    api: ReplayApi | None = None
    name: str = "gitlab_job_replay"

    def scan(self) -> list[ScanSignal]:
        jobs = self.jobs()
        replay_each(self.name, jobs, lambda slug: self.replay_project(slug, jobs[slug]))
        return []

    def replay_project(self, slug: str, names: frozenset[str], *, since: datetime | None = None) -> Replayed:
        """The finished runs of *names* in default-branch pipelines that moved since the cursor, as their job events."""
        api = self.api or GitLabAPI()
        if not names or (info := api.resolve_project(slug)) is None:
            return Replayed()
        started = timezone.now()
        from_when = (
            since or ReplayCursor.objects.read_until(project=slug, family=JOB_FAMILY) or started - FIRST_LOOKBACK
        )
        project: RawAPIDict = {"id": info.project_id, "path_with_namespace": info.path_with_namespace}
        query = urlencode({"ref": info.default_branch, "updated_after": from_when.isoformat(), "per_page": PAGE})
        replayed = Replayed()
        for pipeline in api.get_json_paginated(f"projects/{info.project_id}/pipelines?{query}", require_list=True):
            for job in api.get_json_paginated(
                f"projects/{info.project_id}/pipelines/{pipeline.get('id')}/jobs", require_list=True
            ):
                if job.get("name") in names and job.get("finished_at"):
                    replayed += _ingest(job_payload(project, job))
        ReplayCursor.objects.advance(project=slug, family=JOB_FAMILY, to=started - OVERLAP)
        return replayed


def _ingest(payload: RawAPIDict, *, delivery_id: str = "") -> Replayed:
    try:
        record = gitlab_ingestion_record(
            payload, delivery_id=delivery_id, event_header="", origin=IncomingEvent.Origin.POLL, occurred_at=None
        )
    except ValueError as refusal:
        project = payload.get("project")
        path = project.get("path_with_namespace") if isinstance(project, dict) else ""
        logger.warning("gitlab replay: a %s change of %s was skipped, %s", payload.get("object_kind"), path, refusal)
        count_ingest("gitlab:replay_skipped")
        return Replayed(skipped=1)
    return Replayed.of(ingest(record))
