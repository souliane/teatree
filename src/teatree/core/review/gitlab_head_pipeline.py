"""Which GitLab pipeline speaks for a merge request's head commit — shared by the merge gate and the MR listing."""

import logging
import re
from collections.abc import Callable
from typing import TypedDict, cast

logger = logging.getLogger(__name__)
TRAIN_REF_SUFFIX = "/train"


class GitlabPipeline(TypedDict, total=False):
    """One entry of GitLab's ``merge_requests/<iid>/pipelines`` list."""

    id: object
    sha: object
    ref: object
    source: object
    status: object
    created_at: object
    web_url: object
    allow_merge_on_skipped_pipeline: object
    merged_source_sha: object


#: A merged results pipeline runs on GitLab's merge of the head into the target, never on the head itself.
_MERGED_RESULT_REF = re.compile(r"refs/merge-requests/\d+/merge")
_MERGE_COMMIT_PARENTS = 2
_MERGED_SOURCE_CAPACITY = 2048
_MERGED_SOURCE: dict[str, str] = {}


def with_merged_sources(pipelines: list[object], parents_of: Callable[[str], list[str] | None]) -> list[object]:
    """Name the head each merged results pipeline tested: the second parent of the merge commit it ran on."""
    return [_with_merged_source(entry, parents_of) for entry in pipelines]


def _with_merged_source(entry: object, parents_of: Callable[[str], list[str] | None]) -> object:
    if not isinstance(entry, dict) or not _MERGED_RESULT_REF.fullmatch(str(entry.get("ref") or "")):
        return entry
    sha = str(entry.get("sha") or "")
    if sha not in _MERGED_SOURCE:
        parents = parents_of(sha) if sha else None
        if parents is None or len(parents) != _MERGE_COMMIT_PARENTS:
            return entry
        if len(_MERGED_SOURCE) >= _MERGED_SOURCE_CAPACITY:
            _MERGED_SOURCE.clear()
        _MERGED_SOURCE[sha] = parents[1]
    return {**entry, "merged_source_sha": _MERGED_SOURCE[sha]}


#: Heads already reported unmatched: a listing re-reads every open MR each tick.
_REPORTED_UNMATCHED: set[tuple[str, int, str]] = set()
_REPORTED_CAPACITY = 512


def reset_unmatched_head_reports() -> None:
    _REPORTED_UNMATCHED.clear()


def _report_unmatched_head_once(slug: str, pr_id: int, head_sha: str, candidate_shas: list[str]) -> None:
    key = (slug, pr_id, head_sha)
    if key in _REPORTED_UNMATCHED:
        return
    if len(_REPORTED_UNMATCHED) >= _REPORTED_CAPACITY:
        _REPORTED_UNMATCHED.clear()
    _REPORTED_UNMATCHED.add(key)
    logger.info(
        "GitLab head pipeline: none matches MR head %s for %s#%s (non-train candidates: %s) — failing closed",
        head_sha,
        slug,
        pr_id,
        candidate_shas,
    )


def is_merge_train_pipeline(pipeline: object) -> bool:
    """Whether a GitLab pipeline is a merge-train run: its source says so, or its ref is the train ref."""
    if not isinstance(pipeline, dict):
        return False
    return pipeline.get("source") == "merge_train" or str(pipeline.get("ref") or "").endswith(TRAIN_REF_SUFFIX)


def select_head_pipeline(
    pipelines: list[object],
    head_sha: str,
    *,
    slug: str,
    pr_id: int,
) -> GitlabPipeline | None:
    """Pick the pipeline for the MR head commit, ignoring merge-train pipelines.

    The ``…/merge_requests/<iid>/pipelines`` endpoint interleaves merge-train
    pipelines (each on a transient train SHA, often canceled the moment the
    train re-bases) ahead of the real head-branch pipeline, so ``pipelines[0]``
    is not reliably the head pipeline. Match on the MR head SHA instead. When
    the head SHA is known but no pipeline matches it, the head commit has no
    pipeline of its own. An unnamed head or an unreadable candidate ahead of
    the match leaves the selection unverified.
    """
    if not head_sha:
        return None
    candidates: list[str] = []
    for entry in pipelines:
        if not isinstance(entry, dict):
            return None
        if is_merge_train_pipeline(entry):
            continue
        pipeline = cast("GitlabPipeline", entry)
        sha = pipeline.get("sha")
        if not isinstance(sha, str) or not sha.strip():
            return None
        if _MERGED_RESULT_REF.fullmatch(str(pipeline.get("ref") or "")):
            source = pipeline.get("merged_source_sha")
            if not isinstance(source, str) or not source.strip():
                return None
            sha = source
        if head_sha == sha:
            return pipeline
        candidates.append(sha)
    _report_unmatched_head_once(slug, pr_id, head_sha, candidates)
    return None
