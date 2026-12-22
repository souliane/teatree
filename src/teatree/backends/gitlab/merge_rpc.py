"""GitLab §17.4.3 merge RPC over the httpx client — no binary, no second transport.

The nine merge-RPC methods :class:`~teatree.backends.gitlab.GitLabCodeHost` exposes
speak REST over the :class:`~teatree.backends.gitlab.api.GitLabAPI` transport every other
GitLab read already uses — one transport for the whole forge, and one credential
(``GITLAB_TOKEN``) instead of an ambient binary login.

Raw I/O only. Every transient / head-moved / policy-refusal verdict stays in
:mod:`teatree.core.merge.merge_response`, which classifies the
``(returncode, stdout, stderr)`` triple — so :meth:`GitLabApiMergeRpc.merge_pr_squash_bound`
renders an HTTP outcome back into that triple (status code AND response body) and
the byte-for-byte error parity the keystone tests pin is unchanged.
"""

import datetime as dt
import json
import logging
from typing import NotRequired, TypedDict, cast

import httpx

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.merge_trains import merges_through_train, scanned_text_is_live, train_join
from teatree.config.closed_projects import refuses_write
from teatree.core.backend_protocols import (
    CHANGED_PATHS_UNAVAILABLE,
    HEAD_SHA_UNREADABLE,
    ROLLUP_QUERY_FAILED,
    BackendResolutionError,
    ForgeMergeResult,
    MergeConflictState,
    PrMergeState,
    PrMessage,
)
from teatree.core.evidence.forge_content import CarrierMerge, PrCarriers, PrContentSnapshot
from teatree.core.forge_merge_result import TRANSPORT_FAILURE_PREFIX, forge_merge_result, merge_transport_failure
from teatree.core.intake.mr_source import same_gitlab_project
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.core.pr_message import TEXT_CHANGED_SINCE_SCAN
from teatree.core.review.gitlab_head_pipeline import with_merged_sources
from teatree.types import RawAPIDict
from teatree.utils.repo_argument import has_dot_segment, project_endpoint

logger = logging.getLogger(__name__)

# Every way the transport can fail to hand back a parsed body: a non-2xx status
# (``get_json`` raise_for_status-es), a transport-level failure, an unresolved
# credential, or an unparsable payload (``json.JSONDecodeError`` is a ``ValueError``).
# The reads below catch this union and degrade to their fail-closed sentinel — the
# same verdict the pre-port non-zero ``glab`` exit produced.
_READ_FAILURES = (httpx.HTTPError, BackendResolutionError, ValueError)

# GitLab merge methods that land a merge commit when ``squash`` is false; ``ff`` fast-forwards instead.
MERGE_COMMIT_METHODS = frozenset({"merge", "rebase_merge"})


class _MergePayload(TypedDict):
    sha: str
    squash: bool
    merge_commit_message: str
    squash_commit_message: NotRequired[str]


def _mr_endpoint(slug: str, pr_id: int) -> str:
    """The MR's REST path, with the project identifier URL-encoded.

    GitLab's REST API takes the project identifier ``group/repo`` (or
    ``group/subgroup/repo``) URL-encoded — the slashes become ``%2F``. One
    function builds it for every endpoint below, so no read can address a
    differently-spelled project.
    """
    return f"{project_endpoint(slug)}/merge_requests/{pr_id}"


#: ``detailed_merge_status`` values while GitLab is still computing mergeability; ``has_conflicts`` is a default then.
_UNSETTLED_MERGE_STATUSES = frozenset({"", "checking", "unchecked", "preparing"})


def conflict_state(mr: RawAPIDict) -> MergeConflictState:
    """Map GitLab's conflict fields onto the conflict axis.

    ``has_conflicts`` answers on its own, whatever else blocks the merge (draft, approvals, CI,
    threads); only a status GitLab is still computing leaves a false ``has_conflicts`` unknown.
    """
    conflicts = mr.get("has_conflicts")
    detailed_status = str(mr.get("detailed_merge_status") or "").lower()
    if conflicts is True or detailed_status == "conflict":
        return MergeConflictState.CONFLICTED
    if conflicts is False and detailed_status not in _UNSETTLED_MERGE_STATUSES:
        return MergeConflictState.CLEAN
    return MergeConflictState.UNKNOWN


def merge_state_of(mr: RawAPIDict) -> PrMergeState:
    state = str(mr.get("state") or "").upper()  # "merged" → "MERGED"
    squash_oid = str(mr.get("squash_commit_sha") or "")
    raw_oid = str(mr.get("merge_commit_sha") or "")
    oid = raw_oid or squash_oid
    if state == "MERGED" and not oid:
        oid = str(mr.get("sha") or "")
    merge_user = mr.get("merge_user")
    merged_by = mr.get("merged_by")
    primary = merge_user.get("username") if isinstance(merge_user, dict) else None
    fallback = merged_by.get("username") if isinstance(merged_by, dict) else None
    login = primary if isinstance(primary, str) and primary.strip() else fallback
    login = login if isinstance(login, str) else ""
    return PrMergeState(
        state=state,
        merge_commit_oid=oid,
        conflict=conflict_state(mr),
        merged_by=login,
        merged_at=str(mr.get("merged_at") or ""),
        squash_commit_oid=squash_oid,
        raw_merge_commit_oid=raw_oid,
    )


def settled_conflict(mr: RawAPIDict) -> bool:
    """Whether GitLab has finished checking *mr* and reports a conflict."""
    settled = str(mr.get("detailed_merge_status") or "").lower() not in _UNSETTLED_MERGE_STATUSES
    return settled and conflict_state(mr) is MergeConflictState.CONFLICTED


def _merged_carrier(raw: object, *, branch: str, own_iid: int) -> CarrierMerge | None:
    if not isinstance(raw, dict) or raw.get("state") != "merged" or raw.get("target_branch") != branch:
        return None
    merged_sha = str(raw.get("merge_commit_sha") or raw.get("squash_commit_sha") or "")
    url = str(raw.get("web_url") or "")
    if raw.get("iid") == own_iid or not merged_sha or not url:
        return None
    return CarrierMerge(url=url, merged_sha=merged_sha, merged_at=str(raw.get("merged_at") or ""))


class GitLabApiMergeRpc:
    """The §17.4.3 GitLab merge surface — MR reads plus the SHA-bound squash merge."""

    def __init__(self, client: GitLabAPI) -> None:
        self._client = client

    def _fetch_mr(self, *, slug: str, pr_id: int) -> RawAPIDict | None:
        """The ``merge_requests/{iid}`` object, or ``None`` when it could not be read.

        The head-SHA, merge-state, draft-flag, author and provenance reads all pull
        the same MR object; centralising the request plus the failure/shape guard
        leaves each reader as just its field extraction.
        """
        data = self._read(_mr_endpoint(slug, pr_id))
        return cast("RawAPIDict", data) if isinstance(data, dict) else None

    def _clear_squash_on_merge(self, *, slug: str, pr_id: int) -> ForgeMergeResult | None:
        """Make the MR stop squashing on merge, or return why a ``--no-squash`` merge must not run.

        GitLab squashes on merge whenever the MR's own ``squash`` flag is on, whatever the ``squash`` of the
        merge call says, and a project whose squash option is ``default_on`` creates every MR with the flag on.
        So the flag is cleared on the MR first, then read back: the forge keeps squashing under ``always``, and
        a merge started then would land the squash commit this mode exists to avoid.
        """
        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        if mr is None:
            return _unreadable_squash_flag(slug, pr_id)
        if not squashes_on_merge(mr):
            return None
        if (failure := self._turn_squash_off(slug=slug, pr_id=pr_id)) is not None:
            return failure
        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        if mr is None:
            return _unreadable_squash_flag(slug, pr_id)
        return self._still_squashing(slug=slug, pr_id=pr_id) if squashes_on_merge(mr) else None

    def _turn_squash_off(self, *, slug: str, pr_id: int) -> ForgeMergeResult | None:
        """``PUT merge_requests/<iid>`` with ``squash: false``; ``None`` when the forge took it."""
        from teatree.utils.write_landing import write_landed

        try:
            response = self._client.put_response(_mr_endpoint(slug, pr_id), {"squash": False})
        except httpx.RequestError as exc:
            return merge_transport_failure(exc)
        except BackendResolutionError as exc:
            return ForgeMergeResult(returncode=1, stdout="", stderr=str(exc), merged_sha="")
        return None if write_landed(response.status_code) else forge_merge_result(response)

    def _still_squashing(self, *, slug: str, pr_id: int) -> ForgeMergeResult:
        project = self._read(project_endpoint(slug))
        option = project.get("squash_option") if isinstance(project, dict) else None
        stderr = _still_squashing_message(slug, pr_id, option)
        return ForgeMergeResult(returncode=1, stdout="", stderr=stderr, merged_sha="")

    def _read(self, endpoint: str) -> object:
        """A GET whose every failure mode degrades to ``None``, logged not swallowed."""
        if has_dot_segment(endpoint):
            logger.warning("GitLab merge-RPC read of %s refused: it resolves to another route", endpoint)
            return None
        try:
            return self._client.get_json(endpoint)
        except _READ_FAILURES as exc:
            logger.warning("GitLab merge-RPC read of %s failed (%s) — failing closed", endpoint, exc)
            return None

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        """The MR's head sha, or :data:`HEAD_SHA_UNREADABLE` when the MR could not be read.

        An unreadable MR payload is the forge declining to answer, and a caller told
        ``""`` cannot distinguish that from "the head moved" — so it reports a re-review
        nobody needs. A READABLE MR carrying no ``sha`` still yields ``""``.
        """
        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        return str(mr.get("sha") or "") if mr is not None else HEAD_SHA_UNREADABLE

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        """State + merge commit + the CONFLICT axis.

        ``conflict`` defaults to ``UNKNOWN``, and leaving it there is not free: the
        conflict scanner treats every non-``CLEAN`` verdict as a signal, so an
        unpopulated axis manufactures one "MR merge state unreadable" signal per open
        GitLab MR, on every sweep, forever — noise that is indistinguishable from the
        genuine "the forge is still computing mergeability" case it exists to report.
        The MR payload already carries the answer, so it is read here via
        :func:`conflict_state` rather than left blank.
        """
        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        return PrMergeState(state="", merge_commit_oid="") if mr is None else merge_state_of(mr)

    def fetch_pr_author(self, *, slug: str, pr_id: int) -> str:
        """The MR author ``username`` — the §17.4.3 author-gate input.

        Returns ``""`` on any error; the empty author is fail-closed at the
        keystone (an author that cannot be proved trusted does not auto-merge
        on a public repo).
        """
        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        if mr is None:
            return ""
        author = mr.get("author")
        if not isinstance(author, dict):
            return ""
        return str(cast("RawAPIDict", author).get("username") or "")

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> RawAPIDict:
        """The author, labels and source branch the forge reports for the MR; empty when unread, which owns nothing."""
        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        if mr is None:
            return {}
        return {"author": mr.get("author"), "labels": mr.get("labels"), "source_branch": mr.get("source_branch")}

    def fetch_pr_last_push(self, *, slug: str, pr_id: int) -> dt.datetime | None:
        """When the MR's current head was pushed, which no label or note moves; ``None`` when unreadable."""
        from teatree.backends.gitlab.approval_at_head import head_pushed_at

        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        versions = self._read(f"{_mr_endpoint(slug, pr_id)}/versions?per_page=100")
        if mr is None or not isinstance(versions, list):
            return None
        return head_pushed_at(cast("list[RawAPIDict]", versions), str(mr.get("sha") or ""))

    def fetch_pr_same_repo(self, *, slug: str, pr_id: int) -> bool | None:
        """Tri-state head-branch provenance — the §17.4.3 fork gate input.

        A same-repo MR has ``source_project_id == target_project_id``; a fork MR
        crosses projects. Any forge error or a non-integer project id returns
        ``None`` so the provenance gate fails closed to the identity+visibility
        author check. This is what makes GitLab overlay MRs cross the same gate.
        """
        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        return same_gitlab_project(mr) if mr is not None else None

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        pipelines = self._read(f"{_mr_endpoint(slug, pr_id)}/pipelines")
        if not isinstance(pipelines, list) or not all(isinstance(entry, dict) for entry in pipelines):
            return [ROLLUP_QUERY_FAILED]
        entries = with_merged_sources(
            cast("list[object]", pipelines), lambda sha: self._client.commit_parents(slug, sha)
        )
        rollup = cast("list[RawAPIDict]", entries)
        if not any(str(entry.get("status") or "").lower() == "skipped" for entry in rollup):
            return rollup
        allowed = self._allows_merge_on_skipped_pipeline(slug)
        return [{**entry, "allow_merge_on_skipped_pipeline": allowed} for entry in rollup]

    def _allows_merge_on_skipped_pipeline(self, slug: str) -> bool | None:
        """The project's "skipped pipelines are considered successful" setting; ``None`` when unreadable."""
        try:
            project = self._client.resolve_project(slug)
        except _READ_FAILURES as exc:
            logger.warning("GitLab project read of %s failed (%s) — its skipped-pipeline setting is unknown", slug, exc)
            return None
        return project.allow_merge_on_skipped_pipeline if project is not None else None

    def fetch_pr_changed_paths(self, *, slug: str, pr_id: int) -> list[str]:
        """Every changed path on the MR — PAGINATED (§17.4.3, substrate detector).

        The ``merge_requests/<iid>/diffs`` endpoint is paginated; a single
        un-paginated call truncated a large MR's diff and a substrate change past
        the first page went undetected. Any read failure returns the
        ``CHANGED_PATHS_UNAVAILABLE`` sentinel so the caller fails CLOSED (holds
        the merge) rather than judging a partial list: a non-list page, a malformed
        cursor or the 100-page bound make the read unavailable. A renamed file
        lists both its old and its new path.
        """
        endpoint = f"{_mr_endpoint(slug, pr_id)}/diffs?per_page=100"
        try:
            return ForgeDiff(lambda: self._client.get_json_paginated(endpoint, require_list=True)).paths()
        except (*_READ_FAILURES, TypeError) as exc:
            logger.warning("GitLab MR diff read of %s failed (%s) — failing closed", endpoint, exc)
            return [CHANGED_PATHS_UNAVAILABLE]

    def fetch_pr_carriers(self, *, slug: str, pr_id: int) -> PrCarriers:
        """The merged MRs to the same branch that contain this MR's head commit, or why that cannot be read."""
        mr = self._fetch_mr(slug=slug, pr_id=pr_id) or {}
        head, branch = str(mr.get("sha") or ""), str(mr.get("target_branch") or "")
        if not head or not branch:
            return PrCarriers(unreadable=f"no head commit or target branch read for {slug}!{pr_id}")
        containing = self._read(f"{project_endpoint(slug)}/repository/commits/{head}/merge_requests")
        if not isinstance(containing, list):
            return PrCarriers(unreadable=f"the merge requests containing {head} of {slug}!{pr_id} could not be read")
        merged = (_merged_carrier(raw, branch=branch, own_iid=pr_id) for raw in containing)
        return PrCarriers(tuple(carrier for carrier in merged if carrier is not None))

    @staticmethod
    def fetch_pr_content_snapshot(*, slug: str, pr_id: int) -> PrContentSnapshot:
        return PrContentSnapshot(
            unreadable=f"the content probe is not implemented for GitLab merge requests ({slug}!{pr_id})"
        )

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage | None:
        """The MR title and description, or ``None`` when the MR could not be read with a title."""
        mr = self._fetch_mr(slug=slug, pr_id=pr_id)
        if mr is None:
            return None
        title, description = mr.get("title"), mr.get("description") or ""
        if not isinstance(title, str) or not title.strip() or not isinstance(description, str):
            return None
        return PrMessage(title=title, body=description, url=str(mr.get("web_url") or ""))

    def merge_pr_squash_bound(
        self, *, slug: str, pr_id: int, expected_head_oid: str, message: PrMessage, squash: bool = True
    ) -> ForgeMergeResult:
        """``PUT merge_requests/<iid>/merge`` bound to *expected_head_oid*, squashed unless ``squash=False``.

        Every landed commit carries only *message*: the squash commit its title, the merge
        commit (a squash on a merge-method project lands one too) its title and body.

        Issued NON-idempotently: a merge that reached GitLab and only lost its
        response must not be blindly replayed by the retry transport (the replay
        would 405 and brick the keystone). Core owns the merge retry —
        :func:`core.merge.execution.execute_bound_merge` re-probes whether the
        merge actually landed before each one.
        """
        if refuses_write(slug):
            return ForgeMergeResult(
                returncode=1, stdout="", stderr=f"closed to the factory: no merge in {slug}", merged_sha=""
            )
        project = self._read(project_endpoint(slug))
        if not squash and (refusal := _merge_commit_refusal(slug, project)):
            return ForgeMergeResult(returncode=1, stdout="", stderr=refusal, merged_sha="")
        if not squash and (not_cleared := self._clear_squash_on_merge(slug=slug, pr_id=pr_id)) is not None:
            return not_cleared
        if merges_through_train(project):
            return self._join_merge_train(
                slug=slug, pr_id=pr_id, expected_head_oid=expected_head_oid, message=message, squash=squash
            )
        return self._merge_directly(
            slug=slug, pr_id=pr_id, expected_head_oid=expected_head_oid, message=message, squash=squash
        )

    def _merge_directly(
        self, *, slug: str, pr_id: int, expected_head_oid: str, message: PrMessage, squash: bool
    ) -> ForgeMergeResult:
        endpoint = f"{_mr_endpoint(slug, pr_id)}/merge"
        payload: _MergePayload = {"sha": expected_head_oid, "squash": squash, "merge_commit_message": message.as_text()}
        if squash:
            payload["squash_commit_message"] = message.title
        try:
            response = self._client.put_response(endpoint, payload, idempotent=False)
        except httpx.RequestError as exc:
            return merge_transport_failure(exc)
        except BackendResolutionError as exc:
            return ForgeMergeResult(returncode=1, stdout="", stderr=str(exc), merged_sha="")
        result = forge_merge_result(response)
        if not squash and result.returncode == 0:
            return flag_squashed_anyway(result, slug=slug, pr_id=pr_id)
        return result

    def _join_merge_train(
        self, *, slug: str, pr_id: int, expected_head_oid: str, message: PrMessage, squash: bool
    ) -> ForgeMergeResult:
        """The train lands the head once its train pipeline passes, with the title and description the gate scanned."""
        if not scanned_text_is_live(self._fetch_mr(slug=slug, pr_id=pr_id), message.as_text()):
            stderr = f"refusing to put {slug}!{pr_id} on its merge train: {TEXT_CHANGED_SINCE_SCAN}"
            return ForgeMergeResult(returncode=1, stdout="", stderr=stderr, merged_sha="")
        endpoint, payload = train_join(project_endpoint(slug), pr_id, sha=expected_head_oid, squash=squash)
        try:
            response = self._client.post_response(endpoint, payload)
        except httpx.RequestError as exc:
            return merge_transport_failure(exc)
        except BackendResolutionError as exc:
            return ForgeMergeResult(returncode=1, stdout="", stderr=str(exc), merged_sha="")
        return forge_merge_result(response)


def squashes_on_merge(mr: RawAPIDict) -> bool:
    """Whether GitLab will squash this MR when it merges: the MR's own flag or the project's effective option."""
    return mr.get("squash") is True or mr.get("squash_on_merge") is True


def _unreadable_squash_flag(slug: str, pr_id: int) -> ForgeMergeResult:
    """The MR could not be read, so its squash flag is unknown: no verdict yet, which core retries."""
    stderr = f"{TRANSPORT_FAILURE_PREFIX}: could not read the squash flag of {slug}!{pr_id}"
    return ForgeMergeResult(returncode=1, stdout="", stderr=stderr, merged_sha="")


def _still_squashing_message(slug: str, pr_id: int, option: object) -> str:
    return (
        f"refusing a --no-squash merge of {slug}!{pr_id}: GitLab still squashes it on merge after its squash "
        f"flag was cleared (the project's squash option is {option or 'unreadable'!s}); merge without "
        f"--no-squash, or set the project's squash option to default_off or never"
    )


def flag_squashed_anyway(result: ForgeMergeResult, *, slug: str, pr_id: int) -> ForgeMergeResult:
    """A merge that asked for no squash and still carries a squash commit landed wrong: say so, keep the success.

    The merge is irreversible, so it stays a success for the caller's bookkeeping (the CLEAR is consumed and the
    ticket follows), and the discrepancy is logged at ERROR and returned on stderr for whoever reads the outcome.
    """
    try:
        landed = json.loads(result.stdout) if result.stdout.strip() else {}
    except json.JSONDecodeError:
        return result
    squash_oid = str(landed.get("squash_commit_sha") or "") if isinstance(landed, dict) else ""
    if not squash_oid:
        return result
    message = (
        f"{slug}!{pr_id} was merged with --no-squash and GitLab squashed it anyway (squash commit {squash_oid[:10]}): "
        f"the branch's own commits are not parents of the merge commit"
    )
    logger.error(message)
    return ForgeMergeResult(returncode=0, stdout=result.stdout, stderr=message, merged_sha=result.merged_sha)


def _merge_commit_refusal(slug: str, project: object) -> str:
    """Why a no-squash merge would land no merge commit on *slug*, else ``""`` — unreadable refuses."""
    method = project.get("merge_method") if isinstance(project, dict) else None
    return "" if method in MERGE_COMMIT_METHODS else _merge_commit_refusal_message(slug, method)


def _merge_commit_refusal_message(slug: str, method: object) -> str:
    return (
        f"refusing a --no-squash merge of {slug}: its GitLab merge method is {method or 'unreadable'!s}, "
        f"which does not land a merge commit — the second parent a no-squash merge exists to keep would be lost"
    )
