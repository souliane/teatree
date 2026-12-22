"""The open merge-request head and the checks observed during one follow-up decision."""

import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial

from teatree.core.intake.forge_payload import gitlab_closed_or_draft, head_sha
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.gitlab_pipeline import GitLabChecks
from teatree.core.models.ticket_start_record import StartHold
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.own_mr_ci_facts import RedPipelineFacts
from teatree.loop.scanners.pr_sweep_types import PrSummary
from teatree.merge_gates import merge_gate_rows as gate_rows
from teatree.merge_gates.followup_signal import DeferredFollowup, approved_wait, at_head, followup_signal
from teatree.merge_gates.merge_e2e import release_held_armed_merge
from teatree.merge_gates.merge_train import merges_through_train
from teatree.merge_gates.own_mr_scope import factory_prefixes
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OpenMergeHead:
    mr: GitLabMergeRequest
    ref: PrRef
    pr: PrSummary
    detail: RawAPIDict
    checks: gate_rows.HeadChecks


type _Judge = Callable[[OpenMergeHead], ScanSignal | DeferredFollowup | None]


@dataclass(frozen=True, slots=True)
class ListedJudge:
    head: str
    judge: _Judge
    approval: Callable[[GitLabMergeRequest, str], bool | str]
    owner_merges: bool = False


def judged_at_open_head(url: str, listed: ListedJudge) -> ScanSignal | DeferredFollowup | None:
    confirmed = ""
    try:
        if StartHold.covers(url):
            held = followup_signal("waiting", url, "the owner put a start hold on this merge request")
            return at_head(held, listed.head)
        mr = GitLabMergeRequest.for_url(url)
        detail = mr.detail()
        if gitlab_closed_or_draft(detail):
            return None
        head = GitLabMergeRequest.open_head(detail)
        ref = pr_ref_from_url(url)
        if not head or ref is None:
            wait = followup_signal("waiting", url, "the current merge request state, head or reference is unreadable")
            return at_head(wait, listed.head or head_sha(detail).strip())
        confirmed = head
        outcome = _judge_head(listed, mr, ref, head, detail)
    except Exception as exc:
        logger.exception("own MR merge: cannot judge %s", url)
        wait = followup_signal("waiting", url, f"could not finish the merge decision ({type(exc).__name__})")
        return at_head(wait, confirmed or listed.head, confirmed=bool(confirmed))
    if isinstance(outcome, DeferredFollowup):
        return replace(outcome, head=confirmed)
    return at_head(outcome, confirmed, confirmed=True) if outcome is not None else None


def _judge_head(
    listed: ListedJudge, merge_request: GitLabMergeRequest, ref: PrRef, head: str, detail: RawAPIDict
) -> ScanSignal | DeferredFollowup | None:
    url = merge_request.url
    pr = PrSummary(
        slug=ref.slug,
        number=ref.pr_id,
        head_sha=head,
        is_draft=False,
        has_changes_requested=False,
        url=url,
        title=str(detail.get("title") or ""),
        host_kind="gitlab",
    )
    ci = _read_checks(ref, head)
    evidence = partial(RedPipelineFacts.merge_hold, url=url, head_sha=head, checks=ci)
    checks = gate_rows.HeadChecks(gate_rows.ci_row(ci.status), evidence)
    if early := _early_wait(merge_request, detail, owner_merges=listed.owner_merges):
        checks.observe_approval(partial(listed.approval, merge_request, head))
        return approved_wait(early, approved_green=checks.eligible)
    outcome = listed.judge(OpenMergeHead(merge_request, ref, pr, detail, checks))
    if isinstance(outcome, DeferredFollowup):
        return replace(outcome, approved_green=checks.eligible)
    return approved_wait(outcome, approved_green=checks.eligible) if outcome else None


def _early_wait(merge_request: GitLabMergeRequest, detail: RawAPIDict, *, owner_merges: bool) -> ScanSignal | None:
    url = merge_request.url
    if held := release_held_armed_merge(merge_request, detail):
        return followup_signal("waiting", url, held)
    joins = url.startswith(factory_prefixes()) or owner_merges
    if not joins and merges_through_train(merge_request.project_settings()):
        reason = "its project merges through a merge train, which only the factory's own merge requests join"
        return followup_signal("merge_train_unsupported", url, reason)
    return None


def _read_checks(ref: PrRef, head: str) -> GitLabChecks:
    with suppress(Exception):
        return CodeHostQuery.for_ref(ref).gitlab_checks(head_sha=head)
    return GitLabChecks()
