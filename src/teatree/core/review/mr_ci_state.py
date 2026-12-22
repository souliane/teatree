"""A merge request's :class:`~teatree.core.review.mr_triage.CiState`, read off the LIST payload.

Everything here reads the payload a forge already returned, so nothing fetches:
a caller holding the row holds the answer. The vocabulary is
:class:`CiState` — the triage ladder's four states — so the batch gate, the
triage scanner and the open-merge-request scanner cannot disagree about what
"green" means.

:data:`CI_BY_STATUS` is deliberately an ALLOWLIST rather than a
green-or-else split. A cancelled or manual pipeline, and any status
nobody has seen, resolve to ``UNKNOWN`` — never satisfying a green and never
naming a failure the author could act on — because a status outside the table
is a status this code does not understand, and guessing which side of the line
it falls on is how a not-passed pipeline gets read as passed.

A ``skipped`` pipeline (every job excluded by ``rules:``) is settled, so this
review-readiness vocabulary reads it as green. Whether it may MERGE is a separate
question the merge gate answers from the project's own setting. So is a head the
forge confirms has no CI to run, while a head whose CI exists but whose pipeline the
forge has not created yet is still pending.
"""

from typing import cast

from teatree.core.review.gitlab_head_pipeline import select_head_pipeline
from teatree.core.review.mr_triage import CiState
from teatree.types import RawAPIDict

#: Set by the head-pipeline reader on a head with no pipeline: whether the repository defines CI there.
CI_DEFINITION_FIELD = "ci_definition"
NO_CI_DEFINED = "no_ci_defined"
PIPELINE_NOT_CREATED = "pipeline_not_created"

#: The keys any forge populates with a pipeline/CI status. A payload carrying
#: NONE of them was never enriched — its CI is unreadable, not red.
PIPELINE_FIELDS = ("head_pipeline", "status_check_rollup", "mergeable_state", CI_DEFINITION_FIELD)

#: A pipeline is green only when it explicitly succeeded.
GREEN_STATUSES = frozenset({"success", "succeeded", "passed"})

#: The forge's pipeline vocabulary, reduced to the states the ladder reads.
CI_BY_STATUS: dict[str, CiState] = {
    **dict.fromkeys(GREEN_STATUSES, CiState.GREEN),
    "skipped": CiState.GREEN,
    NO_CI_DEFINED: CiState.GREEN,
    PIPELINE_NOT_CREATED: CiState.PENDING,
    "running": CiState.PENDING,
    "pending": CiState.PENDING,
    "created": CiState.PENDING,
    "preparing": CiState.PENDING,
    "scheduled": CiState.PENDING,
    "waiting_for_resource": CiState.PENDING,
    "failed": CiState.FAILED,
    "failure": CiState.FAILED,
    "error": CiState.FAILED,
    "red": CiState.FAILED,
}


def carries_pipeline_field(pr: RawAPIDict) -> bool:
    return any(name in pr for name in PIPELINE_FIELDS)


def without_pipeline_evidence(pr: RawAPIDict) -> RawAPIDict:
    """Keep the merge request metadata when none of its CI evidence is current."""
    return {key: value for key, value in pr.items() if key not in PIPELINE_FIELDS}


def pipeline_status(pr: RawAPIDict) -> str:
    """The most relevant pipeline state across host shapes; ``""`` when absent.

    GitLab merge requests expose ``head_pipeline.status``; GitHub pull requests
    expose a nested ``status_check_rollup`` or ``mergeable_state``.
    """
    pipeline = pr.get("head_pipeline")
    if isinstance(pipeline, dict):
        status = cast("RawAPIDict", pipeline).get("status")
        if isinstance(status, str):
            return status
    rollup = pr.get("status_check_rollup")
    if isinstance(rollup, dict):
        state = cast("RawAPIDict", rollup).get("state")
        if isinstance(state, str):
            return state
    for field in ("mergeable_state", CI_DEFINITION_FIELD):
        if isinstance(state := pr.get(field), str):
            return state
    return ""


def ci_state_from_status(status: str) -> CiState:
    return CI_BY_STATUS.get(status.casefold(), CiState.UNKNOWN)


def ci_state(pr: RawAPIDict) -> CiState:
    head = pr.get("sha")
    if not isinstance(head, str) or not head.strip():
        return CiState.UNKNOWN
    if isinstance(pipeline := pr.get("head_pipeline"), dict):
        selected = select_head_pipeline([pipeline], head, slug=str(pr.get("web_url") or ""), pr_id=0)
        return ci_state_from_status(str(selected.get("status") or "")) if selected else CiState.UNKNOWN
    if isinstance(rollup := pr.get("status_check_rollup"), dict) and rollup.get("sha") == head:
        return ci_state_from_status(str(rollup.get("state") or ""))
    if "head_pipeline" not in pr or pr["head_pipeline"] is not None:
        return CiState.UNKNOWN
    return ci_state_from_status(str(pr.get(CI_DEFINITION_FIELD) or ""))
