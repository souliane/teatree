"""The pull request reads behind the merge path, from one REST read of the pull request, and the merge entry.

Each read answers its protocol's own "unreadable" value rather than an empty one, so a failed read never passes for
a fact. A GitHub merge is the forge writer's owner verb, sent in a person's name; an instance merging as its owner sends
it itself through the one guarded write, which lets out only the merge its gate decided, at that head.
"""

from functools import partial
from typing import cast

from teatree.backends.github.api import api_get, api_get_paginated, api_write
from teatree.backends.github.branch_reads import merged_pulls_for_commit
from teatree.backends.github.merge_checks import required_rollup
from teatree.backends.github.merge_queue import QueueStanding
from teatree.backends.types import dig
from teatree.core.backend_protocols import (
    CHANGED_PATHS_UNAVAILABLE,
    HEAD_SHA_UNREADABLE,
    DraftState,
    ForgeMergeResult,
    MergeConflictState,
    PrMergeState,
    PrMessage,
)
from teatree.core.evidence.forge_content import CarrierMerge, PrCarriers
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.core.pr_message import TEXT_CHANGED_SINCE_SCAN
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError

MERGE_REFUSED = "a GitHub merge is only the forge writer's owner verb, never the code host's"
#: Opens every refusal decided here, in the words the merge-response classifier reads as a verdict, never a retry.
NOT_MERGEABLE = "not mergeable"
_CONFLICT = {True: MergeConflictState.CLEAN, False: MergeConflictState.CONFLICTED}
_DRAFT = {True: DraftState.DRAFT, False: DraftState.NOT_DRAFT}


def _text(data: object, *keys: str) -> str:
    value = dig(data, *keys)
    return value if isinstance(value, str) else ""


def merge_payload(head: str, merge_commit_message: str, *, squash_title: str, squash: bool) -> RawAPIDict:
    """The merge of exactly *head*, titled and described with the scanned merge commit message."""
    title, _, body = merge_commit_message.partition("\n")
    return {
        "sha": head,
        "merge_method": "squash" if squash else "merge",
        "commit_title": squash_title or title,
        "commit_message": body.strip(),
    }


def merge_state_of(pull: RawAPIDict) -> PrMergeState:
    """REST says ``open``/``closed`` plus ``merged``; ``mergeable`` is null while GitHub recomputes it."""
    merged = pull.get("merged") is True
    state = "MERGED" if merged else _text(pull, "state").upper()
    oid = _text(pull, "merge_commit_sha") if merged else ""
    mergeable = pull.get("mergeable")
    return PrMergeState(
        state=state,
        merge_commit_oid=oid,
        conflict=_CONFLICT.get(mergeable, MergeConflictState.UNKNOWN)
        if isinstance(mergeable, bool)
        else MergeConflictState.UNKNOWN,
        merged_by=_text(pull, "merged_by", "login"),
        merged_at=_text(pull, "merged_at"),
        raw_merge_commit_oid=oid,
    )


def _merged_carrier(raw: RawAPIDict, *, branch: str, own_number: int) -> CarrierMerge | None:
    if raw.get("number") == own_number:
        return None
    target = _text(raw, "base", "ref")
    if target and target != branch:
        return None
    merged_at, merged_sha, url = _text(raw, "merged_at"), _text(raw, "merge_commit_sha"), _text(raw, "html_url")
    if not (isinstance(raw.get("number"), int) and target and merged_sha and url):
        msg = "an associated pull request lacks its identity, target or merge evidence"
        raise ValueError(msg)
    return CarrierMerge(url=url, merged_sha=merged_sha, merged_at=merged_at)


class GitHubMergeReads:
    def __init__(self, token: str) -> None:
        self._token = token

    def _pull(self, slug: str, pr_id: int) -> RawAPIDict | None:
        try:
            pull = api_get(f"repos/{slug}/pulls/{pr_id}", token=self._token)
        except CommandFailedError:
            return None
        return cast("RawAPIDict", pull) if isinstance(pull, dict) else None

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        """A forge that did not answer is :data:`HEAD_SHA_UNREADABLE`, never a PR without a head."""
        pull = self._pull(slug, pr_id)
        return HEAD_SHA_UNREADABLE if pull is None else _text(pull, "head", "sha")

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        pull = self._pull(slug, pr_id)
        return PrMergeState(state="", merge_commit_oid="") if pull is None else merge_state_of(pull)

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        draft = (self._pull(slug, pr_id) or {}).get("draft")
        return _DRAFT[draft] if isinstance(draft, bool) else DraftState.UNKNOWN

    def fetch_pr_author(self, *, slug: str, pr_id: int) -> str:
        """``""`` on any error: an author that cannot be proved trusted is refused at the merge."""
        return _text(self._pull(slug, pr_id), "user", "login")

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> RawAPIDict:
        """The author, labels and source branch the forge reports; empty when unread, which owns nothing."""
        pull = self._pull(slug, pr_id)
        if pull is None:
            return {}
        return {"user": pull.get("user"), "labels": pull.get("labels"), "source_branch": _text(pull, "head", "ref")}

    def fetch_pr_same_repo(self, *, slug: str, pr_id: int) -> bool | None:
        """``False`` for a fork head; ``None`` when either repository is unread, so the gate fails closed."""
        pull = self._pull(slug, pr_id)
        head, base = _text(pull, "head", "repo", "full_name"), _text(pull, "base", "repo", "full_name")
        return head.casefold() == base.casefold() if head and base else None

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        return required_rollup(slug, pr_id, token=self._token)

    def fetch_pr_changed_paths(self, *, slug: str, pr_id: int) -> list[str]:
        """Every changed path, all pages, a rename's old path too; a failed read is the fail-closed sentinel."""
        try:
            endpoint = f"repos/{slug}/pulls/{pr_id}/files?per_page=100"
            return ForgeDiff(lambda: api_get_paginated(endpoint, token=self._token, strict=True)).paths()
        except (CommandFailedError, TypeError, ValueError):
            return [CHANGED_PATHS_UNAVAILABLE]

    def fetch_pr_carriers(self, *, slug: str, pr_id: int) -> PrCarriers:
        """The merged PRs to the same branch that contain this PR's head commit, or why that cannot be read."""
        pull = self._pull(slug, pr_id)
        sha, branch = _text(pull, "head", "sha"), _text(pull, "base", "ref")
        if not sha or not branch:
            return PrCarriers(unreadable=f"no head commit or base branch read for {slug}#{pr_id}")
        try:
            containing = merged_pulls_for_commit(repo=slug, sha=sha, token=self._token)
            merged = (_merged_carrier(raw, branch=branch, own_number=pr_id) for raw in containing)
            return PrCarriers(tuple(carrier for carrier in merged if carrier is not None))
        except (CommandFailedError, TypeError, ValueError):
            return PrCarriers(unreadable=f"could not read all pull requests containing {sha} of {slug}#{pr_id}")

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage | None:
        pull = self._pull(slug, pr_id)
        title, body = _text(pull, "title"), (pull or {}).get("body") or ""
        if not title.strip() or not isinstance(body, str):
            return None
        return PrMessage(title=title, body=body, url=_text(pull, "html_url"))

    def merge_pr_squash_bound(
        self, *, slug: str, pr_id: int, expected_head_oid: str, message: PrMessage, squash: bool
    ) -> ForgeMergeResult:
        """Refused unless the keystone gated this merge as the owner's; the guarded write then admits only that one."""
        from teatree.core.merge.bound_token import gated_merge

        if gated_merge() != (slug.casefold(), pr_id, expected_head_oid):
            return ForgeMergeResult(returncode=4, stdout="", stderr=f"{slug}#{pr_id}: {MERGE_REFUSED}")
        if (standing := QueueStanding.read(slug, pr_id, token=self._token)) is None:
            unread = f"{NOT_MERGEABLE}: the merge queue standing of {slug}#{pr_id} could not be read"
            return ForgeMergeResult(returncode=1, stdout="", stderr=unread)
        try:
            if standing.queued_branch:
                return self._join_merge_queue(standing, slug, pr_id, expected_head_oid, message)
            payload = merge_payload(expected_head_oid, message.as_text(), squash_title=message.title, squash=squash)
            merged = api_write(f"repos/{slug}/pulls/{pr_id}/merge", payload, method="PUT", token=self._token)
        except CommandFailedError as failed:
            return ForgeMergeResult(returncode=1, stdout="", stderr=failed.stderr)
        return ForgeMergeResult(returncode=0, stdout="", stderr="", merged_sha=_text(merged, "sha"))

    def queue_hold(self, *, slug: str, pr_id: int, head: str, url: str) -> str:
        """Why the pull request is held: its own queue entry is unknown, or left over a changed text; else ``""``."""
        from teatree.core.merge.car_leave import leave_own_car, tell_of_a_car_left_riding
        from teatree.core.merge.train_scan import UnknownOwnCar, own_car_unknown, text_changed_since_the_factory_joined

        ref = PrRef(slug, pr_id, "github")
        unknown = own_car_unknown(ref, head)
        changed = text_changed_since_the_factory_joined(ref, head, partial(self._live_text, slug, pr_id))
        if not (changed or unknown):
            return ""
        if (standing := QueueStanding.read(slug, pr_id, token=self._token)) is None:
            return f"{NOT_MERGEABLE}: the merge queue standing of {slug}#{pr_id} could not be read"
        if not standing.entry_id:
            return ""
        if changed and leave_own_car(ref, standing.car, partial(standing.leave_queue, token=self._token)):
            return (
                f"{TEXT_CHANGED_SINCE_SCAN}: the factory took its own entry off the merge queue at {head[:8]} "
                "and scans the text again"
            )
        if changed:
            tell_of_a_car_left_riding(url, head)
        if not unknown:
            return ""
        line = UnknownOwnCar.line(head)
        UnknownOwnCar.report(ref, url=url, line=line)
        return line

    def _live_text(self, slug: str, pr_id: int) -> str | None:
        return None if (live := self.fetch_pr_message(slug=slug, pr_id=pr_id)) is None else live.as_text()

    def _join_merge_queue(
        self, standing: QueueStanding, slug: str, pr_id: int, head: str, message: PrMessage
    ) -> ForgeMergeResult:
        """The queue lands the head once its own checks pass, with the title and description the gate scanned."""
        refusal = standing.refusal(head, live_text=self._live_text(slug, pr_id), scanned_text=message.as_text())
        if refusal:
            return ForgeMergeResult(returncode=1, stdout="", stderr=f"{NOT_MERGEABLE}: {slug}#{pr_id}: {refusal}")
        standing.join(head, token=self._token)
        return ForgeMergeResult(returncode=0, stdout="", stderr="", merged_sha="", joined_merge_train=True)
