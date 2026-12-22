"""Render a forge merge answer as the ``(returncode, stdout, stderr)`` triple the merge-response classifier reads.

A leaf module on purpose: the GitLab backend and the writer's caller both render a forge answer this way, and
neither may import ``teatree.core.merge`` (its package imports the models, which are not ready when the CLI assembles).
"""

import json
import logging
from typing import TYPE_CHECKING, cast

import httpx

from teatree.core.backend_protocols import ForgeMergeResult

if TYPE_CHECKING:
    from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

# A transport-level failure means the forge issued NO verdict, so it must classify TRANSIENT (core re-probes
# whether the merge actually landed before each retry): this prefix is the classifier's own vocabulary for it.
TRANSPORT_FAILURE_PREFIX = "temporary failure reaching the GitLab API"
#: A merge answers 200 with the merged request; joining a merge train answers 201 (on it) or 202 (joins once green).
_JOINED_TRAIN_STATUSES = frozenset({httpx.codes.CREATED, httpx.codes.ACCEPTED})


def merge_transport_failure(exc: httpx.RequestError) -> ForgeMergeResult:
    """A merge whose request never got an answer — rendered so core retries it."""
    logger.warning("GitLab bound merge failed at the transport (%s: %s)", type(exc).__name__, exc)
    stderr = f"{TRANSPORT_FAILURE_PREFIX}: {type(exc).__name__}: {exc}"
    return ForgeMergeResult(returncode=1, stdout="", stderr=stderr, merged_sha="")


def forge_merge_result(response: httpx.Response) -> ForgeMergeResult:
    """Render the merge response into the triple ``core.merge.merge_response`` reads.

    The status code AND the body go into stderr because both carry classification
    signal: GitLab answers a moved head with ``409`` plus ``SHA does not match HEAD
    of source branch`` (head-moved), a re-merge with ``405`` and an unmergeable MR
    with ``422`` (policy refusals, never retried), and an outage with ``502``/``503``/
    ``504`` (transient) — the exact markers the classifier matches on.
    """
    from teatree.utils.write_landing import write_landed

    body = response.text
    if not write_landed(response.status_code):
        logger.warning("GitLab bound merge refused with HTTP %s: %s", response.status_code, body.strip())
        return ForgeMergeResult(
            returncode=1,
            stdout=body,
            stderr=f"HTTP {response.status_code}: {body.strip()}",
            merged_sha="",
        )
    if response.status_code in _JOINED_TRAIN_STATUSES:
        return ForgeMergeResult(returncode=0, stdout=body, stderr="", merged_sha="", joined_merge_train=True)
    return ForgeMergeResult(returncode=0, stdout=body, stderr="", merged_sha=_merged_sha(body))


def _merged_sha(body: str) -> str:
    """The landed commit from a successful merge body; ``""`` when unreadable.

    An empty ``merged_sha`` is not a failure — the caller falls back to the bound
    head OID, so a truncated success body still records the right landing.
    """
    try:
        merged = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        return ""
    if not isinstance(merged, dict):
        return ""
    payload = cast("RawAPIDict", merged)
    return str(payload.get("merge_commit_sha") or payload.get("sha") or "")
