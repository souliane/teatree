"""The review flow table, walked event by event (``docs/blueprint/review-flow.md``)."""

from dataclasses import replace

import pytest

from teatree.core.review.review_flow import (
    CHECK,
    EYES,
    QUESTION,
    REVIEW_TABLE,
    GitLabAction,
    ReviewFacts,
    ReviewState,
    decide_review,
    true_of_message,
)


def _walk(start: ReviewFacts, steps: list[tuple[dict[str, object], ReviewState, set[str], GitLabAction]]) -> None:
    facts = start
    for change, state, reactions, gitlab in steps:
        facts = replace(facts, **change)
        decision = decide_review(facts)
        assert (decision.state, decision.reactions, decision.gitlab) == (state, frozenset(reactions), gitlab), change


def test_a_nit_only_review_ends_approved_with_eyes_and_check_and_never_a_question() -> None:
    _walk(
        ReviewFacts(),
        [
            ({}, ReviewState.SEEN, set(), GitLabAction.NONE),
            ({"ours": True}, ReviewState.CLAIMED, set(), GitLabAction.REVIEW),
            ({"running": True}, ReviewState.REVIEWING, set(), GitLabAction.NONE),
            ({"running": False, "reviewed_at_head": True}, ReviewState.APPROVABLE, {EYES}, GitLabAction.APPROVE),
            (
                {"approved_at_head": True, "approved_by_us": True},
                ReviewState.APPROVED,
                {EYES, CHECK},
                GitLabAction.NONE,
            ),
            ({"mr_open": False}, ReviewState.MERGED_OR_CLOSED, {EYES, CHECK}, GitLabAction.NONE),
        ],
    )


def test_blockers_end_in_comments_and_a_moved_head_re_enters_review_with_nothing_claimed() -> None:
    reviewed = ReviewFacts(ours=True, reviewed_at_head=True, reviewed_older_head=True, blockers=2)
    _walk(
        reviewed,
        [
            ({}, ReviewState.COMMENTS_PENDING, set(), GitLabAction.POST_BLOCKERS),
            ({"blockers_carried": 1}, ReviewState.COMMENTS_PENDING, set(), GitLabAction.POST_BLOCKERS),
            ({"blockers_carried": 2}, ReviewState.COMMENTS_POSTED, {EYES, QUESTION}, GitLabAction.NONE),
            ({"blockers_carried": 1}, ReviewState.COMMENTS_PENDING, set(), GitLabAction.POST_BLOCKERS),
            (
                {"reviewed_at_head": False, "blockers": 0, "blockers_carried": 0},
                ReviewState.RE_REVIEW,
                set(),
                GitLabAction.REVIEW_DIFF,
            ),
            ({"running": True}, ReviewState.REVIEWING, set(), GitLabAction.NONE),
            ({"running": False, "reviewed_at_head": True}, ReviewState.APPROVABLE, {EYES}, GitLabAction.APPROVE),
        ],
    )


def test_a_closed_unmerged_merge_request_keeps_what_the_review_showed() -> None:
    clean = ReviewFacts(ours=True, reviewed_at_head=True, mr_open=False)
    held = replace(clean, blockers=1, blockers_carried=1)

    assert true_of_message([decide_review(clean)]) == {EYES}
    assert true_of_message([decide_review(held)]) == {EYES, QUESTION}
    assert true_of_message([decide_review(replace(held, merged=True))]) == frozenset()
    assert decide_review(held).gitlab is GitLabAction.NONE


def test_a_clean_review_waits_for_green_checks_before_the_approval() -> None:
    reviewed = ReviewFacts(ours=True, reviewed_at_head=True, checks_green=False)

    assert decide_review(reviewed).state is ReviewState.CHECKS_PENDING
    assert (
        decide_review(replace(reviewed, checks_green=True, held_without_blocker=True)).state
        is ReviewState.CHECKS_PENDING
    )
    assert decide_review(replace(reviewed, checks_green=True)).approve


def test_an_approval_of_ours_does_not_stand_as_approved_over_red_checks_or_a_standing_hold() -> None:
    approved = ReviewFacts(ours=True, reviewed_at_head=True, approved_at_head=True, approved_by_us=True)

    for contradicted in (replace(approved, checks_green=False), replace(approved, held_without_blocker=True)):
        decision = decide_review(contradicted)
        assert decision.state is ReviewState.CHECKS_PENDING
        assert not decision.approve
        assert decision.reactions == {EYES, CHECK}
    assert decide_review(approved).state is ReviewState.APPROVED


def test_only_approvable_asks_for_a_new_approval() -> None:
    asking = {state for state, row in REVIEW_TABLE.items() if row.gitlab is GitLabAction.APPROVE}

    assert asking == {ReviewState.APPROVABLE}


def test_a_colleagues_approval_shows_the_check_on_a_merge_request_we_do_not_review() -> None:
    assert decide_review(ReviewFacts(approved_at_head=True)).reactions == {CHECK}


@pytest.mark.parametrize("state", list(ReviewState))
def test_every_state_has_one_row(state: ReviewState) -> None:
    assert state in REVIEW_TABLE


def test_eyes_and_question_are_true_of_a_message_until_every_merge_request_it_names_is_settled() -> None:
    facts = ReviewFacts(ours=True, reviewed_at_head=True, blockers=1, blockers_carried=1)
    held = decide_review(facts)
    approved = decide_review(replace(facts, approved_at_head=True))
    merged = decide_review(replace(facts, mr_open=False, merged=True))

    assert true_of_message([held]) == {EYES, QUESTION}
    assert true_of_message([held, merged]) == {EYES, QUESTION}
    assert true_of_message([approved]) == {CHECK}
    assert true_of_message([merged]) == frozenset()
    assert true_of_message([approved, held]) == {EYES, QUESTION}
    assert true_of_message([]) == frozenset()
