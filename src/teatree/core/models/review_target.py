"""Which pull request and head is a reviewing task answerable for? — one resolver.

The READER (:func:`~teatree.core.models.phase_landing.phase_landing_evidence`) and the
WRITER (:mod:`teatree.agents.review_envelope_recorder`) both ask this one resolver, so
the writer's key and the reader's key cannot disagree.

:func:`verdict_at` is the read-back the writer verifies its own persistence with, and it
queries exactly what the consumers do — :meth:`ReviewVerdict.objects.for_pr`'s
``slug__iexact``, the predicate the merge gate's ``effective_state_at`` and the
landed-work guard both read. A stricter read-back would refuse a row those consumers can
see, which is a false "never persisted" on a forge slug spelled another way.
"""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.review_state import reviewed_head
from teatree.core.modelkit.task_failure_taxonomy import REVIEW_UNRECORDABLE_PREFIX
from teatree.core.models.auto_review_dispatch import LOOP_SCANNER_HOLDER, AutoReviewDispatch
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.review_checkout import pre_open_head, review_pull_requests
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.reviewer_assignment import assigned_reviewer_identity_at
from teatree.core.models.self_pr_review_claim import SelfPrReviewClaim
from teatree.core.models.self_review import SelfReview
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket

REVIEW_RETRY_HEAD_KEY = "review_retry_head_by_task"
REVIEW_RUN_HEAD_KEY = "review_run_head_by_task"
MOVED_REVIEW_RETRY_HEADS_KEY = "review_retry_after_move"
#: On an attempt result whose merge_safe verdict was returned while the checks still ran: the head it waits at.
AWAITING_CHECKS_KEY = "awaiting_checks"


@dataclass(frozen=True, slots=True)
class ReviewTarget:
    """The pull request a reviewing task's verdict binds to, and the head it judged.

    ``head_sha`` is the tree the verdict binds to: the head the review was ARMED for,
    unless the branch advanced mid-review and the verdict landed at the newer one
    (``AutoReviewDispatch.recorded_head_sha``), which is then the head every consumer
    must read — the writer's key and the landed-work guard's key are one fact.

    It is empty when the PR is known but the tree under review is not — a
    reviewer ticket whose ``reviewed_sha`` was never stamped. That is a distinct state from
    "no PR at all" (which resolves to ``None``): the verdict IS owed to a merge guard here,
    so the writer refuses rather than dropping it, while a task answerable for no PR keeps
    its pre-existing completion.
    """

    slug: str
    pr_id: int
    head_sha: str
    #: The head the arming claim row is keyed on; it stays put when ``head_sha`` rebinds.
    claim_head_sha: str
    #: The forge the PR lives on, so a live-head read addresses the right API.
    host_kind: str = "gitlab"
    #: The identity this dispatch path holds the per-MR review lock under, or ``""`` for a
    #: path that took none and cannot know whose identity did (``MRReviewLock.resolve``
    #: releases on the unnamed one, never on a named non-holder).
    lock_holder: str = ""
    #: The per-head claim table that ARMED this run — the dispatch ledger when the task
    #: carries its FK, else the self-PR marker. Read by the refusal terminal, which
    #: is RUN-scoped and may touch only the claim that armed the run; the RESOLVE terminal
    #: ignores it, because a recorded verdict is a fact about the TREE and retires every
    #: claim on it. Defaults to the marker so a path with no claim at all resolves
    #: to a no-op lookup rather than to the ledger that holds the review lock.
    armed_by: "type[AutoReviewDispatch | SelfPrReviewClaim]" = SelfPrReviewClaim
    #: No claim armed a head: an author ticket's own recorded PR, whose verdict binds to the live head.
    bind_live_head: bool = False
    #: Actual forge URL, including the host; slug and number alone can collide.
    pr_url: str = ""

    def assigned_reviewer_identity(self) -> str:
        return assigned_reviewer_identity_at(slug=self.slug, pr_id=self.pr_id, head_sha=self.head_sha)


def review_target_for_ticket(ticket: "Ticket", *, include_recorded_pr: bool = False) -> ReviewTarget | None:
    """The PR + head *ticket* itself is, or ``None`` when its ``issue_url`` names no PR.

    A reviewer-role ticket IS the PR — its ``issue_url`` names it and
    ``extra["reviewed_sha"]`` names the head a later push rewrites, so the answer is always
    about a head some reviewer actually judged. Split out of :func:`review_target_for_task`
    so the seams that MINT a reviewing task, where no dispatch row exists yet, read the
    head through this same resolver rather than re-deriving it.

    A caller opting into ``include_recorded_pr`` can also target the ticket's sole live recorded PR.
    """
    reviewed_pr = pr_ref_from_url(ticket.issue_url)
    if reviewed_pr is None:
        return _recorded_pr_target(ticket) if include_recorded_pr else None
    reviewed_sha = reviewed_head(ticket.extra)
    return ReviewTarget(
        slug=reviewed_pr.slug,
        pr_id=reviewed_pr.pr_id,
        head_sha=reviewed_sha,
        claim_head_sha=reviewed_sha,
        host_kind=reviewed_pr.host_kind,
        pr_url=ticket.issue_url,
    )


def review_target_for_task(task: "Task") -> ReviewTarget | None:
    """The PR + head *task*'s review is answerable for, or ``None`` when it is answerable for none.

    Most-authoritative first: the auto-review dispatch carries ``(slug, pr_id,
    head_sha)`` and holds the per-MR lock. Failing that, the ticket itself is the answer,
    and failing that, the one live PR an issue-anchored ticket records.
    """
    run_heads = (task.ticket.extra or {}).get(REVIEW_RUN_HEAD_KEY, {})
    run_head = str(run_heads.get(str(task.pk), "")) if isinstance(run_heads, dict) else ""
    retry_heads = (task.ticket.extra or {}).get(REVIEW_RETRY_HEAD_KEY, {})
    retry_head = str(retry_heads.get(str(task.pk), "")) if isinstance(retry_heads, dict) else ""
    dispatch = task.auto_review_dispatches.order_by("-pk").first()  # ty: ignore[unresolved-attribute]
    if dispatch is not None:
        dispatched_pr = pr_ref_from_url(dispatch.pr_url)
        return ReviewTarget(
            slug=dispatch.slug,
            pr_id=dispatch.pr_id,
            head_sha=run_head or retry_head or (dispatch.recorded_head_sha or dispatch.head_sha).strip(),
            claim_head_sha=dispatch.head_sha.strip(),
            host_kind="gitlab" if dispatched_pr is None else dispatched_pr.host_kind,
            lock_holder=LOOP_SCANNER_HOLDER,
            armed_by=AutoReviewDispatch,
            pr_url=dispatch.pr_url,
        )
    target = review_target_for_ticket(task.ticket) or _recorded_pr_target(task.ticket, task)
    if target is not None and run_head:
        return replace(target, head_sha=run_head, claim_head_sha=target.claim_head_sha if retry_head else run_head)
    return replace(target, head_sha=retry_head) if target is not None and retry_head else target


def own_pr_review_ref(task: "Task", phase: str) -> PrRef | None:
    """The PR an author ticket's own review arms against; deliberately without the resolver's recorded-PR fallback."""
    ticket = task.ticket
    if normalize_phase(phase) not in ENVELOPE_VERDICT_PHASES or ticket.role != ticket.Role.AUTHOR:
        return None
    if AutoReviewDispatch.objects.filter(task=task).exists():
        return None
    target = review_target_for_ticket(ticket)
    return None if target is None else PrRef(target.slug, target.pr_id, target.host_kind)


def pin_review_attempt_head(task: "Task") -> None:
    target = review_target_for_task(task)
    if target is None:
        return
    head = target.head_sha or (reviewed_head(task.ticket.extra) if target.bind_live_head else "")
    if not is_commit_sha(head):
        return
    task.ticket.merge_extra(merge_into_dicts={REVIEW_RUN_HEAD_KEY: {str(task.pk): head}})
    task.ticket.refresh_from_db(fields=["extra"])
    recorded = (task.ticket.extra or {}).get(REVIEW_RUN_HEAD_KEY, {})
    if not isinstance(recorded, dict) or recorded.get(str(task.pk)) != head:
        message = f"review attempt head could not be recorded for task {task.pk}"
        raise RuntimeError(message)


def _recorded_pr_target(ticket: "Ticket", task: "Task | None" = None) -> ReviewTarget | None:
    live = review_pull_requests(ticket, task)
    if len(live) != 1 or (pr := pr_ref_from_url(live[0].url)) is None:
        return None
    return ReviewTarget(
        slug=pr.slug,
        pr_id=pr.pr_id,
        head_sha="",
        claim_head_sha="",
        host_kind=pr.host_kind,
        bind_live_head=True,
        pr_url=live[0].url,
    )


_RETURNED_VERDICTS = frozenset({"merge_safe", "hold", "unverified"})


def _returned_verdict_heads(task: "Task") -> list[tuple[str, object, bool]]:
    """The ``reviewed_sha`` of every verdict a successful attempt returned; ``""`` when it named none."""
    heads: list[tuple[str, object, bool]] = []
    for result in task.attempts.effective().filter(error="").order_by("-pk").values_list("result", flat=True):
        verdict = result.get("review_verdict") if isinstance(result, dict) else None
        if isinstance(verdict, dict) and str(verdict.get("verdict", "")).strip().lower() in _RETURNED_VERDICTS:
            review = SelfReview.from_result(task.pk, result)
            if review is not None:
                heads.append((review.reviewed_sha, verdict.get("reviewed_heads"), review.passed))
    return heads


def recorded_review_outcome(task: "Task") -> ReviewVerdict | None:
    target = review_target_for_task(task)
    if target is None:
        return None
    if recorded := verdict_at(target):
        return recorded
    if not target.bind_live_head:
        return None
    return (
        ReviewVerdict.objects.filter(
            ticket=task.ticket,
            slug__iexact=target.slug,
            pr_id=target.pr_id,
            reviewed_sha__in=[head for head, _, _ in _returned_verdict_heads(task) if head],
        )
        .order_by("-recorded_at", "-pk")
        .first()
    )


def review_completion_refusal(task: "Task") -> str:
    """Why a verdict-producing review *task* cannot complete yet, or ``""`` when it may.

    The recorded outcome is read twice and both reads stay bound to a head: the verdict at the
    target's own head, and — only when the target binds the live head and an attempt returned a
    verdict — this ticket's verdict at a head that attempt returned. "Any verdict by this ticket
    for the PR at any head" is looser than both and never answers.
    """
    if not task.attempts.exists():
        return "review task cannot complete without a recorded attempt"
    target = review_target_for_task(task)
    returned_heads = _returned_verdict_heads(task)
    recorded = recorded_review_outcome(task) is not None
    self_review = target is None and task.ticket.role == task.ticket.Role.AUTHOR and bool(returned_heads)
    escalated = (
        task.attempts.effective()
        .filter(error="", result__needs_user_input=True)
        .exclude(result__user_input_reason="")
        .exists()
    )
    if self_review:
        head, heads, passed = returned_heads[0]
        return pre_open_head(task.ticket, head, task=task, heads=heads, recorded=passed).refusal
    if recorded or escalated or task.review_skipped() or review_awaits_checks(task):
        return ""
    return "review task cannot complete without a recorded review outcome"


def review_awaits_checks(task: "Task") -> bool:
    return task.attempts.effective().filter(error="", result__has_key=AWAITING_CHECKS_KEY).exists()


def unattachable_verdict_refusal(task: "Task") -> str:
    """Why *task*'s returned verdict reaches no pull request, or ``""`` for a pre-PR self-review.

    An author ticket with no live PR is reviewing its own unshipped work: that verdict stays on
    the task attempt, where the FSM reads it. Anything else answerable for no PR is refused.
    """
    ticket = task.ticket
    live = len(review_pull_requests(ticket, task))
    if ticket.role == ticket.Role.AUTHOR and not live:
        return ""
    recorded = (
        "its one live PR row carries a url that names no pull request"
        if live == 1
        else f"the ticket records {live} live PR(s), not exactly one"
    )
    return (
        f"{REVIEW_UNRECORDABLE_PREFIX}review verdict cannot be attached to a pull request: task {task.pk} "
        f"has no dispatch row, {ticket.issue_url or f'ticket {ticket.pk}'} names no PR, and {recorded} — "
        "no merge guard could ever read this verdict"
    )


def assigned_reviewer_identity_for(task: "Task") -> str:
    """The identity *task*'s review is assigned, or ``""`` when it is answerable for no PR.

    One answer for both halves of the seam — the brief that hands the literal to the agent
    and the recorder that writes it — so the value the reviewer is told cannot drift from
    the value the verdict lands under.
    """
    target = review_target_for_task(task)
    if target is None:
        return ""
    if not target.head_sha and target.bind_live_head:
        target = replace(target, head_sha=reviewed_head(task.ticket.extra))
    return target.assigned_reviewer_identity()


def verdict_at(target: ReviewTarget) -> ReviewVerdict | None:
    """The verdict durably recorded for *target*, or ``None`` — the shared read-back.

    An empty ``head_sha`` can match nothing: a verdict binds to the exact tree it judged, so
    "some verdict at an unknown head" is not an answer any consumer accepts. The slug is
    matched case-insensitively through :meth:`~ReviewVerdict.objects.for_pr`, because a
    forge slug spelled ``Owner/Repo`` names the PR the guards resolve as ``owner/repo``.
    """
    if not target.head_sha:
        return None
    return ReviewVerdict.objects.speaking_verdict_at(slug=target.slug, pr_id=target.pr_id, head_sha=target.head_sha)


__all__ = [
    "ReviewTarget",
    "own_pr_review_ref",
    "recorded_review_outcome",
    "review_completion_refusal",
    "review_target_for_task",
    "review_target_for_ticket",
    "unattachable_verdict_refusal",
    "verdict_at",
]
