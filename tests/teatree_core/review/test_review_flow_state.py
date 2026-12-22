"""The review's facts are read per recorded finding, through the posted-thread home."""

from dataclasses import replace
from typing import TYPE_CHECKING, cast

from django.test import TestCase

from teatree.backends.gitlab import approval_at_head
from teatree.core.models import ReviewVerdict, Ticket
from teatree.core.publishing.forge_head import ForgeHead, register_forge_head_reader
from teatree.core.review.posted_threads import PostedThread, said_text
from teatree.core.review.review_flow import EYES, QUESTION, GitLabAction, ReviewState
from teatree.core.review.review_flow_state import review_decision
from tests._forge_heads import forge_head

if TYPE_CHECKING:
    from teatree.backends.gitlab.http_client import GitLabHTTPClient

_SLUG, _PR_ID = "team/project", 153
_MR = f"https://gitlab.example.com/{_SLUG}/-/merge_requests/{_PR_ID}"
_HEAD, _NEW_HEAD = "a" * 40, "b" * 40
_KEYS = {"severity": "major", "kind": "blocking", "file": "app.py", "line": 217, "summary": "The keys are not loaded."}
_ROLE = {"severity": "major", "kind": "blocking", "file": "api.py", "line": 9, "summary": "The role is not checked."}


def _thread(finding: dict[str, object], *, is_open: bool = True, summary_note: bool = False) -> PostedThread:
    said = said_text(str(finding["summary"]))
    return PostedThread(
        thread_id=str(finding["line"]),
        file="" if summary_note else str(finding["file"]),
        line=0,
        text=said,
        listed=(("blocker", str(finding["file"]), said),) if summary_note else (),
        is_open=is_open,
        ours=True,
        permalink="",
    )


def _hold(*findings: dict[str, object], head: str = _HEAD, verdict: str = ReviewVerdict.Verdict.HOLD) -> None:
    ReviewVerdict.objects.create(
        ticket=Ticket.objects.get_or_create(issue_url=_MR, defaults={"role": Ticket.Role.REVIEWER})[0],
        slug=_SLUG,
        pr_id=_PR_ID,
        reviewed_sha=head,
        verdict=verdict,
        reviewer_identity="cold-reviewer",
        reviewer_identity_normalized="cold-reviewer",
        blast_class="logic",
        gh_verify_result="green",
        findings=list(findings),
    )


def _forge(*threads: PostedThread, head: str = _HEAD) -> None:
    forge_head(_MR, ForgeHead(head, approved_at_head=False, threads=threads))


class TestEveryRecordedBlockerMustBeOnTheForge(TestCase):
    def test_one_of_two_blockers_posted_is_still_owed_and_claims_nothing(self) -> None:
        _hold(_KEYS, _ROLE)
        _forge(_thread(_KEYS))

        decision = review_decision(_MR)

        assert decision.state is ReviewState.COMMENTS_PENDING
        assert decision.gitlab is GitLabAction.POST_BLOCKERS
        assert decision.reactions == set()

    def test_both_posted_read_as_comments_posted(self) -> None:
        _hold(_KEYS, _ROLE)
        _forge(_thread(_KEYS), _thread(_ROLE))

        assert review_decision(_MR).reactions == {EYES, QUESTION}

    def test_a_blocker_listed_in_our_summary_note_is_carried(self) -> None:
        _hold(_KEYS)
        _forge(_thread(_KEYS, summary_note=True))

        assert review_decision(_MR).state is ReviewState.COMMENTS_POSTED

    def test_a_blocker_thread_the_author_resolved_is_not_owed_again(self) -> None:
        _hold(_KEYS)
        _forge(_thread(_KEYS, is_open=False))

        decision = review_decision(_MR)

        assert decision.state is ReviewState.COMMENTS_POSTED
        assert decision.gitlab is GitLabAction.NONE

    def test_an_unverified_review_shows_eyes_and_owes_no_approval(self) -> None:
        _hold(head=_HEAD, verdict=ReviewVerdict.Verdict.UNVERIFIED)
        _forge()

        decision = review_decision(_MR)

        assert decision.reactions == {EYES}
        assert not decision.approve

    def test_a_colleagues_open_thread_with_the_same_words_carries_the_point(self) -> None:
        _hold(_KEYS)
        _forge(replace(_thread(_KEYS), ours=False))

        assert review_decision(_MR).state is ReviewState.COMMENTS_POSTED

    def test_an_automation_accounts_thread_with_the_same_words_carries_nothing(self) -> None:
        _hold(_KEYS)
        _forge(replace(_thread(_KEYS), ours=False, by_automation=True))

        assert review_decision(_MR).state is ReviewState.COMMENTS_PENDING

    def test_a_moved_head_claims_nothing_until_it_is_reviewed_again(self) -> None:
        _hold(_KEYS)
        _forge(_thread(_KEYS), head=_NEW_HEAD)

        decision = review_decision(_MR)

        assert decision.state is ReviewState.RE_REVIEW
        assert decision.reactions == set()

    def test_a_thread_from_before_the_push_still_carries_the_same_finding_at_the_new_head(self) -> None:
        _hold(_KEYS)
        _hold(_KEYS, head=_NEW_HEAD)
        _forge(_thread(_KEYS), head=_NEW_HEAD)

        assert review_decision(_MR).state is ReviewState.COMMENTS_POSTED


_PUSHED, _POSTED = "2026-11-18T10:00:00+00:00", "2026-11-18T10:05:00+00:00"
_KEYS_NOTE = {
    "id": 1,
    "system": False,
    "type": "DiffNote",
    "created_at": _POSTED,
    "author": {"username": "factory-bot"},
    "resolved": False,
    "position": {"new_path": "app.py", "new_line": 217},
}


class _GitLabWithOneBlockerPosted:
    base_url = "https://gitlab.example.com/api/v4"

    def __init__(self, body: str = "Blocker: The keys are not loaded.") -> None:
        self.note = {**_KEYS_NOTE, "body": body}

    def get_json(self, endpoint: str) -> dict[str, object]:
        if endpoint.endswith("/approvals"):
            return {"approved_by": [], "approvals_left": 1}
        return {"sha": _HEAD, "author": {"username": "alice"}, "state": "opened"}

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        _ = require_list
        if "/versions" in endpoint:
            return [{"head_commit_sha": _HEAD, "created_at": _PUSHED}]
        return [{"id": "d1", "notes": [self.note]}] if "/discussions" in endpoint else [self.note]


class TestThroughTheGitLabReader(TestCase):
    def test_one_of_two_recorded_blockers_on_gitlab_claims_nothing(self) -> None:
        approval_at_head.forget_forge_heads()
        api = cast("GitLabHTTPClient", _GitLabWithOneBlockerPosted())
        logins = {"factory_logins": ("factory-bot",), "own_logins": {"factory-bot"}}
        register_forge_head_reader(lambda _url, **_: approval_at_head.read_forge_head(api, _SLUG, _PR_ID, **logins))
        _hold(_KEYS, _ROLE)

        decision = review_decision(_MR)

        assert decision.state is ReviewState.COMMENTS_PENDING
        assert decision.reactions == set()

    def test_only_a_non_nit_thread_carries_the_recorded_blocker(self) -> None:
        _hold(_KEYS)
        logins = {"factory_logins": ("factory-bot",), "own_logins": {"factory-bot"}}
        for prefix, state in (
            ("Blocker: ", ReviewState.COMMENTS_POSTED),
            ("", ReviewState.COMMENTS_POSTED),
            ("Nit: ", ReviewState.COMMENTS_PENDING),
        ):
            with self.subTest(prefix=prefix):
                approval_at_head.forget_forge_heads()
                api = cast("GitLabHTTPClient", _GitLabWithOneBlockerPosted(f"{prefix}The keys are not loaded."))
                forge = approval_at_head.read_forge_head(api, _SLUG, _PR_ID, **logins)
                decision = review_decision(_MR, head=forge)

                assert decision.state is state
                assert not decision.approve
