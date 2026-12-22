"""What a fix dispatch tells its agent, and when a fix dispatch has already been overtaken by a push."""

import logging
from dataclasses import dataclass
from typing import Final

from teatree.agents.data_fence import shown_line
from teatree.core.colleague_actions import OWN_MR_REPLIES
from teatree.core.forge_host_factory import code_host_for_url
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.models import BranchUpdateAttempt, RedMrFixAttempt, Task, Ticket
from teatree.core.models.ticket_scheduling import with_reread_first
from teatree.core.models.worktree_occupancy import occupancy_holder
from teatree.core.push.factory_commit_identity import identity_env
from teatree.core.review.fix_reply import FIX_REPLY_FORMAT
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.core.worktree.ticket_branch import branch_hold
from teatree.git_sha import is_full_git_sha
from teatree.loop.dispatch_gates import fix_kind_of
from teatree.loop.dispatch_tables import ActionPayload
from teatree.loop.scanners.own_mr_ci_facts import RedPipelineFacts
from teatree.utils.env import scoped_environ
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

TRUST_THE_CODE_CLAUSE: Final[str] = (
    "If the review or this brief contradicts the code, TRUST THE CODE and say I was wrong."
)

_REVIEW_FINDINGS_BASE = (
    "Auto-scheduled review-findings fix — read unresolved discussions on {pr_url} and "
    "recorded findings via t3 <overlay> review findings <pr-url>, plus prior merge-critic "
    "findings in the coding brief. IMPLEMENT them on that "
    "PR's own branch, run the tests and push once. "
)
_THREADS_SCOPE = (
    "Auto-scheduled review-findings fix — the unresolved review threads on {pr_url} are this task's whole "
    "scope; recorded findings and merge-critic items are not. IMPLEMENT them on that "
    "PR's own branch, run the tests and push once. "
)
_VOICED_REVIEW_FINDINGS_REASON = _REVIEW_FINDINGS_BASE + (
    "On GitLab, answer questions and push-backs in their own thread; "
    f"reply only after the push has landed with '{FIX_REPLY_FORMAT}' to each fixed thread and resolve it. "
    f"A thread the branch already fixes gets '{FIX_REPLY_FORMAT}' naming the commit that fixed it. "
    "Skip any thread whose latest reply is already ours. "
    "Answer, reply and resolve only via t3 review reply-to-discussion and t3 review resolve-discussion; "
    "if either refuses, post nothing by another route. "
    "Never add a top-level comment or change reviewers; escalate only if the fix cannot proceed"
)

#: How much of the text check's refusal a fix brief quotes.
_REFUSAL_CHARS = 600

#: The review-findings entry is the quiet default; the conflict entry forbids rebasing.
FIX_REASON_BY_KIND: dict[str, str] = {
    RedMrFixAttempt.Kind.CI_RED: "Auto-scheduled red-MR fix — debug {pr_url}",
    RedMrFixAttempt.Kind.TEXT_CHECK: (
        "Auto-scheduled merge request text fix — {pr_url}: its title or description fails the repository's check and "
        "the factory could not rewrite it. Rewrite what the check names from the branch's whole change: the title with "
        "`t3 <overlay> publish pr-title`, the description with `t3 <overlay> ticket pr-description` (or `t3 <overlay> "
        "publish pr-body` when no ticket owns the merge request); nothing else changes"
    ),
    RedMrFixAttempt.Kind.MERGE_CONFLICT: (
        "Auto-scheduled merge-conflict fix — resolve {pr_url} by MERGING the target branch "
        "into the head branch, never by rebasing"
    ),
    # A quiet fix must leave review threads unresolved as well as unanswered.
    RedMrFixAttempt.Kind.REVIEW_FINDINGS: _REVIEW_FINDINGS_BASE
    + (
        "Never reply to or resolve a thread. "
        "Never answer a finding on our own MR with another comment. "
        "Escalate only if the fix cannot proceed"
    ),
}


_CONFLICT_ESCAPE = (
    "when the merge cannot be completed, end the task with needs_user_input naming the conflicting paths; "
    "never rebase, force-push or resolve on the target branch"
)


@dataclass(frozen=True, slots=True)
class FixerBrief:
    """The brief a fix dispatch carries: anchored to the heads it was written against, and overrulable by the code."""

    pr_url: str
    head_sha: str
    base_sha: str
    agent_type: str
    escape: str
    checkout_kind: str
    findings: tuple[str, ...] = ()

    def render(self) -> str:
        lines = [
            f"Fix {self.pr_url} as the {self.agent_type} agent, in the {self.checkout_kind}.",
            _anchor("PR head", self.head_sha),
            _anchor("PR base", self.base_sha),
            f"Recorded escape: {self.escape or 'none'}.",
            *(f"- {finding}" for finding in self.findings),
            TRUST_THE_CODE_CLAUSE,
        ]
        return "\n".join(lines)


def _anchor(label: str, sha: str) -> str:
    return f"{label}: verified at {sha}." if sha else f"{label}: not read; read it first."


def fix_reason(payload: ActionPayload, pr_url: str) -> str:
    fix_kind = fix_kind_of(payload)
    reason = FIX_REASON_BY_KIND[fix_kind]
    if fix_kind == RedMrFixAttempt.Kind.REVIEW_FINDINGS and colleague_action_allowed(
        OWN_MR_REPLIES, when_unreadable=False
    ):
        reason = _VOICED_REVIEW_FINDINGS_REASON
    if fix_kind == RedMrFixAttempt.Kind.REVIEW_FINDINGS and payload.get("head_finding") is not True:
        reason = reason.replace(_REVIEW_FINDINGS_BASE, _THREADS_SCOPE, 1)
    reason = reason.format(pr_url=pr_url)
    if fix_kind == RedMrFixAttempt.Kind.REVIEW_FINDINGS:
        return with_reread_first(reason)
    if fix_kind == RedMrFixAttempt.Kind.TEXT_CHECK and (refusal := str(payload.get("refusal") or "")):
        return f"{reason}\nThe check said: {shown_line(refusal, _REFUSAL_CHARS)}"
    if fix_kind == RedMrFixAttempt.Kind.CI_RED and (facts := RedPipelineFacts.for_signal(payload, url=pr_url)):
        return f"{reason}\n{facts.brief(head_sha=str(payload.get('head_sha') or ''))}"
    if fix_kind != RedMrFixAttempt.Kind.MERGE_CONFLICT:
        return reason
    return FixerBrief(
        pr_url=pr_url,
        head_sha=str(payload.get("head_sha") or ""),
        base_sha=str(payload.get("base_sha") or ""),
        agent_type="debugging",
        escape=_CONFLICT_ESCAPE,
        checkout_kind="ticket worktree on the PR head branch",
        findings=(reason, *filter(None, [str(payload.get("conflict_hunks") or "")])),
    ).render()


def merge_target_by_code(ticket: Ticket, payload: ActionPayload, pr_url: str) -> bool:
    """Merge the target into the MR's checkout by code; ``True`` when that merge awaits its push, so no task is due.

    A conflict is recorded on the payload, and the fix brief carries its hunks. A held ticket's branch is left as it is.
    """
    if (hold := branch_hold(ticket, phase="debugging")) is not None:
        logger.info("No target is merged into %s: %s", pr_url, hold)
        return False
    ref = pr_ref_from_url(pr_url)
    held = ticket.tasks.filter(status=Task.Status.CLAIMED).exists()
    row = next(
        (r for r in ticket.worktrees.all() if ref and r.worktree_path and r.repo_path.lower() == ref.slug.lower()), None
    )
    if row is None or held or occupancy_holder(row) is not None:
        return False
    with scoped_environ(identity_env()):
        update = BranchUpdateAttempt.merge_target(
            repo=row.worktree_path,
            branch=row.branch,
            target=resolve_target_branch(ticket, row.worktree_path),
            pr_url=pr_url,
            head_sha=str(payload.get("head_sha") or ""),
        )
    payload["conflict_hunks"] = update.conflict
    return bool(update.head) and update.head != payload.get("head_sha")


def fix_head_refusal(payload: ActionPayload, pr_url: str) -> str:
    """Why the scanned head cannot start a fix round yet."""
    scanned = str(payload.get("head_sha") or "").lower()
    if not is_full_git_sha(scanned):
        return "the scanned head is unreadable"
    live = _live_head(pr_url).lower()
    if not is_full_git_sha(live):
        return "the live head is unreadable"
    if scanned == live:
        return ""
    return f"the head moved from {scanned[:12]} to {live[:12]}"


def _live_head(pr_url: str) -> str:
    ref = pr_ref_from_url(pr_url)
    if ref is None or not ref.host:
        return ""
    try:
        query = _head_query(ref, pr_url)
        return query.live_head_read().sha if query is not None else ""
    except Exception:
        logger.exception("Live head read failed for %s", pr_url)
        return ""


def _head_query(ref: PrRef, pr_url: str) -> CodeHostQuery | None:
    if ref.host == FORGE_HOSTS.get(ref.host_kind):
        return CodeHostQuery.for_ref(ref)
    host = code_host_for_url(pr_url)
    return CodeHostQuery(ref, host) if host is not None else None
