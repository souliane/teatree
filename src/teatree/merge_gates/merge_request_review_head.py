"""A review of an author ticket's own open merge request is armed at a head its worktree and the forge share."""

import hashlib
import logging
from dataclasses import dataclass, replace
from datetime import timedelta

from django.utils import timezone

from teatree.agents.unpublished_work import record_publication
from teatree.core.asking.decision_markers import REVIEW_HELD_PREFIX as QUESTION_MARKER
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import CHECKS_FAILED
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.task_failure_taxonomy import REVIEW_HELD_PREFIX
from teatree.core.models import DeferredQuestion, RedMrFixAttempt, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.models.review_target import own_pr_review_ref
from teatree.core.worktree.branch_classification import patch_landed_source
from teatree.utils import git
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.git_run import git_env_non_interactive, run_strict
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError, TimeoutExpired, run_bounded_group
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

RETRY_AFTER = timedelta(minutes=30)
_FETCH_TIMEOUT_SECONDS = 120.0
_OPEN_STATES = frozenset({"OPEN", "OPENED"})
_REVIEWABLE_CHECKS = frozenset({"green", "pending"})
_SUBJECTS_SHOWN = 10


@dataclass(frozen=True, slots=True)
class _Checkout:
    path: str
    branch: str
    head: str
    dirty: tuple[str, ...]
    unpushed: tuple[str, ...]
    behind: int

    @property
    def unlanded(self) -> bool:
        return bool(self.dirty or self.unpushed)


def hold_or_arm_review(task: Task, *, phase: str) -> TaskAttempt | None:
    """Arm the review at the shared head and return ``None``, or hold the task and return the hold attempt."""
    ref = own_pr_review_ref(task, phase)
    if ref is None:
        return None
    try:
        return _judge(task, ref)
    except Exception:
        logger.exception("own MR review head: cannot judge task %s, so the core refusal decides", task.pk)
        return None


def _judge(task: Task, ref: PrRef) -> TaskAttempt | None:
    forge = CodeHostQuery.for_ref(ref)
    state = forge.pr_merge_state().state.upper()
    if state and state not in _OPEN_STATES:
        return None
    head = forge.live_head_read()
    if not state or head.unreadable:
        return _hold_unverified(task, "the forge did not answer")
    try:
        checkouts = _aligned_checkouts(task, ref, head.sha)
    except (CommandFailedError, OSError, TimeoutExpired) as exc:
        return _hold_unverified(task, f"a worktree cannot be checked against {head.sha[:12]}: {exc}")
    unlanded = [checkout for checkout in checkouts if checkout.unlanded]
    if unlanded:
        return _hold_unlanded(task, head.sha, unlanded)
    return _arm_unless_red(task, ref, forge, head.sha)


def _aligned_checkouts(task: Task, ref: PrRef, forge_head: str) -> list[_Checkout]:
    checkouts = [_read(path, ref, forge_head) for path in _worktree_paths(task.ticket, ref)]
    if dropped := [checkout for checkout in checkouts if _contained(checkout, forge_head)]:
        checkouts = [_drop(checkout, forge_head) if checkout in dropped else checkout for checkout in checkouts]
        record_publication(task.ticket)
    if not any(checkout.unlanded for checkout in checkouts):
        for checkout in checkouts:
            _fast_forward(checkout, forge_head)
    return checkouts


def _contained(checkout: _Checkout, forge_head: str) -> bool:
    return (
        bool(checkout.unpushed)
        and not checkout.dirty
        and _only_real_commits(checkout.path, forge_head)
        and bool(patch_landed_source(checkout.path, "HEAD", forge_head))
    )


def _only_real_commits(path: str, forge_head: str) -> bool:
    """Each local commit changes a file; an empty commit's blank patch matches any blank patch, so it proves nothing."""
    try:
        unique = run_strict(repo=path, args=["rev-list", "--count", f"{forge_head}..HEAD"])
        touching = run_strict(repo=path, args=["rev-list", "--count", f"{forge_head}..HEAD", "--", "."])
    except CommandFailedError:
        return False
    return unique == touching


def _drop(checkout: _Checkout, forge_head: str) -> _Checkout:
    """The forge head already holds every local commit by patch: the checkout is moved onto it, the work stays there."""
    run_strict(repo=checkout.path, args=["reset", "--keep", forge_head])
    logger.info("own MR review head: %s dropped commits the forge head %s holds", checkout.path, forge_head[:12])
    return replace(checkout, head=forge_head, unpushed=(), behind=0)


def _arm_unless_red(task: Task, ref: PrRef, forge: CodeHostQuery, forge_head: str) -> TaskAttempt | None:
    checks = forge.required_checks_status()
    if checks == CHECKS_FAILED:
        return _hold_red(task, ref, forge_head)
    if checks not in _REVIEWABLE_CHECKS:
        return _hold_unverified(task, f"the checks of {forge_head[:12]} are {checks}")
    task.ticket.rearm_review_at(forge_head)
    return None


def _worktree_paths(ticket: Ticket, ref: PrRef) -> list[str]:
    paths = [worktree.worktree_path for worktree in Worktree.objects.for_ticket(ticket).order_by("pk")]
    return [path for path in paths if path and _origin_slug(path) == ref.slug.casefold()]


def _origin_slug(path: str) -> str:
    return slug_from_remote(git.config_value(path, "remote.origin.url")).casefold()


def _read(path: str, ref: PrRef, forge_head: str) -> _Checkout:
    run_bounded_group(
        ["git", "-C", path, "fetch", "-q", "origin", ref.head_ref],
        timeout=_FETCH_TIMEOUT_SECONDS,
        env=git_env_non_interactive(),
    )
    run_strict(repo=path, args=["cat-file", "-e", f"{forge_head}^{{commit}}"])
    return _Checkout(
        path=path,
        branch=git.current_branch(path),
        head=run_strict(repo=path, args=["rev-parse", "HEAD"]),
        dirty=tuple(run_strict(repo=path, args=["diff", "--name-only", "HEAD"]).splitlines()),
        unpushed=tuple(run_strict(repo=path, args=["log", "--format=%s", f"{forge_head}..HEAD"]).splitlines()),
        behind=int(run_strict(repo=path, args=["rev-list", "--count", f"HEAD..{forge_head}"])),
    )


def _fast_forward(checkout: _Checkout, forge_head: str) -> None:
    if checkout.behind:
        run_strict(repo=checkout.path, args=Hooks.FAST_FORWARD_ONLY.on(["merge", "--ff-only", forge_head]))


def _hold_unlanded(task: Task, forge_head: str, unlanded: list[_Checkout]) -> TaskAttempt:
    details = []
    for checkout in unlanded:
        subjects = "; ".join(checkout.unpushed[:_SUBJECTS_SHOWN])
        details.append(
            f"{checkout.path} ({checkout.branch}, at {checkout.head[:12]}): {len(checkout.unpushed)} unpushed "
            f"commit(s) [{subjects}], {checkout.behind} behind, tracked changes in [{', '.join(checkout.dirty)}]"
        )
    unpushed = sum(len(c.unpushed) for c in unlanded)
    changed = sum(len(c.dirty) for c in unlanded)
    behind = sum(c.behind for c in unlanded)
    fingerprint = "|".join(f"{c.head}:{len(c.unpushed)}:{sorted(c.dirty)}" for c in unlanded)
    _ask_owner_once(
        task.ticket,
        f"{forge_head}|{fingerprint}",
        f"Should the unlanded work in the worktree of {_ticket_link(task.ticket)} be landed so its review can start?",
        QuestionCard(
            decision=AdminDecision.IRREVERSIBLE,
            checked=(
                "The worktree holds work the merge request does not have.",
                f"It has {unpushed} unpushed commit(s), {changed} tracked change(s) and is {behind} commit(s) behind.",
            ),
            blocker="A verdict would judge a head that is not on the forge.",
            why="The review starts by itself once the work is landed: merge the forge head in, never rebase, and push.",
        ),
        head=forge_head,
    )
    return _hold(
        task,
        f"{len(unlanded)} worktree(s) hold unlanded work against {forge_head[:12]}: {' | '.join(details)}",
    )


def _hold_red(task: Task, ref: PrRef, forge_head: str) -> TaskAttempt:
    if _fix_attempt_spent(task.ticket, ref, forge_head):
        _ask_owner_once(
            task.ticket,
            f"red|{forge_head}",
            f"Should the pipeline of {_ticket_link(task.ticket)} be fixed so its held review can start?",
            QuestionCard(
                decision=AdminDecision.IRREVERSIBLE,
                checked=(
                    "CI is red at the current head.",
                    "The one automatic fix attempt for this head is spent without a new commit.",
                    "No debugging task is active.",
                ),
                blocker="The review does not run on a red head.",
                why="The review starts by itself once the pipeline is green or a fix is pushed.",
            ),
            head=forge_head,
        )
    return _hold(task, f"CI is red at {forge_head[:12]}")


def _ticket_link(ticket: Ticket) -> str:
    return f"<{ticket.issue_url}|this merge request>" if ticket.issue_url else "this merge request"


def _fix_attempt_spent(ticket: Ticket, ref: PrRef, forge_head: str) -> bool:
    attempts = RedMrFixAttempt.objects.filter(head_sha__iexact=forge_head, kind=RedMrFixAttempt.Kind.CI_RED)
    if not any(_names(attempt.pr_url, ref) for attempt in attempts):
        return False
    debugging = Task.objects.filter(
        ticket=ticket, phase__in=phase_spellings("debugging"), status__in=Task.Status.active()
    )
    return not debugging.exists()


def _names(url: str, ref: PrRef) -> bool:
    other = pr_ref_from_url(url)
    return other is not None and (other.slug.casefold(), other.pr_id) == (ref.slug.casefold(), ref.pr_id)


def _ask_owner_once(ticket: Ticket, state: str, question: str, card: QuestionCard, *, head: str) -> None:
    marker = f"{QUESTION_MARKER}{ticket.pk}:{hashlib.sha256(state.encode()).hexdigest()[:12]}"
    if not DeferredQuestion.objects.filter(dedupe_marker=marker).exists():
        about = replace(ticket_subject(ticket), head=head)
        DeferredQuestion.record(question, dedupe_marker=marker, card=replace(card, about=about))


def _hold_unverified(task: Task, why: str) -> TaskAttempt:
    logger.warning("own MR review head: task %s is held, %s", task.pk, why)
    return _hold(task, why)


def _hold(task: Task, why: str) -> TaskAttempt:
    now = timezone.now()
    result = {"summary": f"{REVIEW_HELD_PREFIX}{why}"}
    latest = task.attempts.effective().order_by("-pk").first()
    if latest is not None and str((latest.result or {}).get("summary", "")).startswith(REVIEW_HELD_PREFIX):
        latest.result = result
        latest.ended_at = now
        latest.save(update_fields=["result", "ended_at"])
        attempt = latest
    else:
        attempt = TaskAttempt.objects.create(task=task, ended_at=now, exit_code=0, error="", result=result)
    task.park(not_before=now + RETRY_AFTER)
    return attempt
