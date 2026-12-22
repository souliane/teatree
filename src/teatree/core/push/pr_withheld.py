"""The ``FastPushOutcome.pr_action`` statuses of a pull request a fast push withholds, and the reason it names."""

from typing import Final

#: A push whose branch could only open a zero-file pull request.
EMPTY_DELTA_PR_SKIP: Final = "skipped-empty-delta"

#: A push whose branch may already have an open pull request that could not be read.
OPEN_REQUEST_UNREAD_PR_SKIP: Final = "skipped-open-request-unread"

#: A push whose branch changes the CI definition: its merge request opens once an admin approves that content.
CI_DEFINITION_PR_SKIP: Final = "skipped-ci-definition-awaits-approval"

#: The words that open what a held merge request waits for, wherever the request is withheld.
HELD_MERGE_REQUEST: Final = "the merge request waits for "

#: A push whose new pull request waits for its branch owner: an admin's answer, or an owner not yet confirmed.
HELD_PR_SKIP: Final = "skipped-held-by-its-owner"

#: A push whose MR would be authored by an identity the forge bars from approving it.
UNAPPROVABLE_AUTHOR_PR_REFUSAL: Final = "refused-unapprovable-author"

#: A push whose branch shrinks a guard rail, which an agent may never ship.
GUARD_RAIL_SHRINK_PR_REFUSAL: Final = "refused-guard-rail-shrink"

#: A push whose pull request text reproduces the owner's words or defers work with no open obligation to carry it.
PR_TEXT_PR_REFUSAL: Final = "refused-pr-text"

PR_PROJECT_REFUSAL: Final = "refused-project"

PR_REFUSALS: Final = frozenset(
    {UNAPPROVABLE_AUTHOR_PR_REFUSAL, GUARD_RAIL_SHRINK_PR_REFUSAL, PR_TEXT_PR_REFUSAL, PR_PROJECT_REFUSAL}
)


def empty_delta_reason(branch: str, target: str) -> str:
    """Name what the three-dot probe established — and a remedy for either direction.

    An empty delta arises just as well from a self-reverting branch or an empty commit, so
    naming a squash-then-merge-back cause would claim more than the probe actually measured.
    """
    return (
        f"branch {branch!r} carries no changes over {target}, so its pull request would "
        f"carry zero files. The push landed, so nothing is lost — if work is missing, "
        f"commit it on {branch!r} and re-run `t3 fast-push`; if it already landed, tear "
        f"the branch down instead."
    )


def open_request_unread_reason(branch: str) -> str:
    return f"whether branch {branch!r} already has an open pull request could not be read, so none is opened"
