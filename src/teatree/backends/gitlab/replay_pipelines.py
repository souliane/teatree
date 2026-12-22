"""Read GitLab merge request pipelines and the exact source commits they tested."""

import logging
import re
from collections.abc import Iterable, Iterator
from datetime import datetime
from functools import partial
from http import HTTPStatus
from itertools import batched
from typing import Protocol
from urllib.parse import quote, urlencode

import httpx

from teatree.backends.gitlab.http_client import parent_ids
from teatree.core.review.gitlab_head_pipeline import with_merged_sources
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

_PAGE = 100
_MR_PIPELINE_REF = re.compile(r"refs/merge-requests/([1-9][0-9]*)/(head|merge)")


class PipelineReplayApi(Protocol):
    def get_json(self, endpoint: str) -> RawAPIDict | list[RawAPIDict] | None: ...

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[RawAPIDict]: ...


def changed_merge_request_pipelines(
    api: PipelineReplayApi, project_id: int, since: datetime
) -> Iterator[tuple[RawAPIDict, RawAPIDict, str]]:
    """Yield each changed pipeline, its MR metadata, and the source SHA the pipeline exercised."""
    query = urlencode({"source": "merge_request_event", "updated_after": since.isoformat(), "per_page": _PAGE})
    pipelines = api.get_json_paginated(f"projects/{project_id}/pipelines?{query}", require_list=True)
    candidates = [
        (pipeline, int(match[1]), match[2])
        for pipeline in pipelines
        if (match := _MR_PIPELINE_REF.fullmatch(str(pipeline.get("ref") or "")))
    ]
    merge_requests = _pipeline_merge_requests(api, project_id, dict.fromkeys(iid for _, iid, _ in candidates))
    parents_of = partial(_pipeline_commit_parents, api, project_id)
    for pipeline, iid, ref_kind in candidates:
        if (merge_request := merge_requests.get(iid)) is None:
            continue
        source_sha = pipeline.get("sha")
        if ref_kind == "merge":
            (bound_pipeline,) = with_merged_sources([pipeline], parents_of)
            source_sha = bound_pipeline.get("merged_source_sha") if isinstance(bound_pipeline, dict) else None
        if not isinstance(source_sha, str) or not source_sha:
            logger.warning("gitlab replay: cannot bind pipeline %s to its source", pipeline.get("id"))
            continue
        yield pipeline, merge_request, source_sha


def _pipeline_merge_requests(api: PipelineReplayApi, project_id: int, iids: Iterable[int]) -> dict[int, RawAPIDict]:
    requests: dict[int, RawAPIDict] = {}
    for batch in batched(iids, _PAGE, strict=False):
        query = urlencode({"state": "all", "iids[]": batch, "per_page": _PAGE}, doseq=True)
        for merge_request in api.get_json_paginated(f"projects/{project_id}/merge_requests?{query}", require_list=True):
            if type(iid := merge_request.get("iid")) is int and iid in batch:
                requests[iid] = merge_request
    return requests


def _pipeline_commit_parents(api: PipelineReplayApi, project_id: int, sha: str) -> list[str] | None:
    try:
        return parent_ids(api.get_json(f"projects/{project_id}/repository/commits/{quote(sha, safe='')}"))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != HTTPStatus.NOT_FOUND:
            raise
        return None
