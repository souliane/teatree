"""A fix round that ended without a new commit: asked of an admin through the blocked step, every option going on."""

from datetime import UTC, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.modelkit.fix_round_decision import smaller_steps_option
from teatree.core.modelkit.git_observations import head_at, head_when
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.modelkit.question_card import CardOption
from teatree.core.models.already_fixed import already_fixed_accepted
from teatree.core.models.blocked_step import BlockedCause, BlockedStep, Retry, Verdict, blocked
from teatree.core.models.finding_standard import DESCRIPTION_ROW_BASIS, FACTORY_BASES, rests_only_on
from teatree.core.models.newest_task import newest_of
from teatree.core.models.self_review import SelfReview
from teatree.core.models.task_lineage import review_rework_tasks
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_checkouts import ticket_worktrees
from teatree.core.models.ticket_worktree_checks import worktree_holding

if TYPE_CHECKING:
    from teatree.core.models.task import Task

FIND_OUT_WHY = "Find out why"
_SUBJECT_NO_COMMIT = "a fix round that ended without a new commit"
_SUBJECT_UNREACHED_HEAD = "a code review that keeps judging a commit the checkout has moved past"


def _judged_checkouts(ticket: Ticket, review: SelfReview) -> list[tuple[str, str]]:
    """(repo, live head) of each checkout *review* held a head for: a repo it named, or the one holding its sha."""
    rows = [row for row in ticket_worktrees(ticket) if row.worktree_path and Path(row.worktree_path).is_dir()]
    if review.reviewed_heads:
        return [(row.repo_path, head_at(row.worktree_path)) for row in rows if review.head_of(row.repo_path)]
    holding = worktree_holding(ticket, review.reviewed_sha) if review.judged(review.reviewed_sha) else None
    return [
        (row.repo_path, head_at(row.worktree_path))
        for row in rows
        if holding is not None and row.worktree_path == holding.worktree_path
    ]


def moved_head(ticket: Ticket, review: SelfReview) -> str:
    """The live head of the first checkout that left the commit *review* held it at, else ''."""
    return next(
        (live for repo, live in _judged_checkouts(ticket, review) if live and not review.judged(live, repo=repo)), ""
    )


def _head_when_queued(checkout: str, fix_round: "Task") -> str:
    if fix_round.created_at is None:
        return ""
    # The reflog keeps whole seconds, so a commit in the round's first second must not read as its start.
    queued = (fix_round.created_at - timedelta(seconds=1)).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S +0000")
    return head_when(checkout, queued)


def round_changed_nothing(ticket: Ticket, review: SelfReview, fix_round: "Task") -> bool:
    """No checkout left the heads *review* held, and none moved while *fix_round* ran."""
    return not moved_head(ticket, review) and ended_where_it_began(ticket, fix_round)


def round_ended_unexplained(ticket: Ticket, review: SelfReview, fix_round: "Task") -> bool:
    """The round moved no head and returned no accepted proof that the branch already holds the fix.

    A round that only carried nits is never asked about: each nit gets one round, so the next review settles it.
    """
    return (
        review.holds_on_a_blocker
        and round_changed_nothing(ticket, review, fix_round)
        and not _proves_the_fix_is_already_there(ticket, fix_round)
        and not _rewrote_the_description_it_holds_on(ticket, review, fix_round)
    )


def _rewrote_the_description_it_holds_on(ticket: Ticket, review: SelfReview, fix_round: "Task") -> bool:
    """Whether *fix_round* rewrote the MR description while only rows about it hold: a re-grade reads it."""
    if not rests_only_on((held.finding for held in review.findings), (DESCRIPTION_ROW_BASIS,)):
        return False
    edits = [edit for edit in (ticket.extra or {}).get("pr_description_edits") or [] if isinstance(edit, dict)]
    own = {edit.get("digest") for edit in edits if edit.get("task") == str(fix_round.pk)}
    return bool(own - {edit.get("digest") for edit in edits if edit.get("task") != str(fix_round.pk)})


def read_fix_rounds(ticket: Ticket) -> None:
    """Read the git that judging the fix rounds of *ticket*'s held code review reads, before a window opens."""
    if (held := SelfReview.open_hold_for(ticket)) is None:
        return
    moved_head(ticket, held)
    for fix_round in review_rework_tasks(ticket.tasks.all(), held.task_pk):
        round_ended_unexplained(ticket, held, fix_round)


def _proves_the_fix_is_already_there(ticket: Ticket, fix_round: "Task") -> bool:
    attempt = fix_round.attempts.effective().order_by("-pk").first()
    return attempt is not None and already_fixed_accepted(attempt.result, ticket_worktrees(ticket))


def ended_where_it_began(ticket: Ticket, fix_round: "Task") -> bool:
    """Whether every checkout of *ticket* still sits at its head when *fix_round* was queued; unknown proves nothing."""
    checkouts = [row.worktree_path for row in ticket_worktrees(ticket) if row.worktree_path]
    on_disk = [checkout for checkout in checkouts if Path(checkout).is_dir()]
    return bool(on_disk) and all(
        (began := _head_when_queued(checkout, fix_round)) and began == head_at(checkout) for checkout in on_disk
    )


def ask_about_the_unmoved_head(fix_round: "Task", *, first_round: "Task", review: SelfReview) -> Verdict:
    named = (
        "The code review holds the change only on acceptance rows of the plan, and names no finding in the code."
        if rests_only_on((held.finding for held in review.findings), FACTORY_BASES)
        else "The code review named findings that only a new commit can clear."
    )
    return blocked(
        BlockedStep(
            cause=BlockedCause.REPEATED_FAILURE,
            subject=_SUBJECT_NO_COMMIT,
            ask="The fix round ended without a new commit, so what should happen next?",
            stuck="The code review holds the change, and the fix round left the branch at the commit it judged.",
            checked=(
                named,
                "The fix round for those findings completed.",
                "The branch is still at the commit the code review judged.",
            ),
            options=(
                CardOption(
                    FIND_OUT_WHY, "I continue the fix round to find why nothing was committed.", recommended=True
                ),
                smaller_steps_option("I continue with the smallest finding on its own and commit it first."),
            ),
            task=fix_round,
            occurrence=str(first_round.pk),
        )
    )


def may_retest_the_moved_head(ticket: Ticket, review: SelfReview, *, after: "Task", live: str) -> bool:
    """Whether a re-test can change what the next review reads; a second hold on one commit asks an admin instead."""
    laps = sum(hold.reviewed_sha == review.reviewed_sha for hold in SelfReview.newest_holds(ticket))
    verdict = blocked(
        BlockedStep(
            cause=BlockedCause.REPEATED_FAILURE,
            subject=_SUBJECT_UNREACHED_HEAD,
            ask="The code review keeps judging a commit the ticket's checkout has moved past, so what should happen?",
            stuck="The code review held one commit again while the checkout is newer, so a re-test changes nothing.",
            checked=(
                f"The code review held the change at one commit {laps} times in this delivery.",
                "The ticket's checkout has newer commits, and a re-test ran between those reviews.",
                "The review reads the merge request's head, so the checkout's newer commits have not reached it.",
            ),
            options=(
                CardOption(
                    FIND_OUT_WHY,
                    "I continue to find why the checkout's commits did not reach the merge request, and deliver them.",
                    recommended=True,
                ),
                smaller_steps_option("I continue with the smallest finding on its own, on the merge request's branch."),
            ),
            task=newest_of(ticket.tasks.filter(phase__in=phase_spellings("coding"))) or after,
            facts=review.reviewed_sha,
            occurrence=f"{review.reviewed_sha}:{live}:{laps}",
            occurrences=laps,
        )
    )
    return isinstance(verdict, Retry)
