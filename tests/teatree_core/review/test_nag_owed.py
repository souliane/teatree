import datetime as dt
from dataclasses import dataclass, field
from typing import Any

import pytest
from django.test import TestCase

from teatree.backends.github.pull_detail import votes_at_head
from teatree.core.backend_protocols import DraftState, PrOpenState
from teatree.core.publishing.forge_head import ForgeHead, HeadVote
from teatree.core.review.nag_owed import (
    ForgeReviewActivity,
    NagVerdict,
    ReviewActivityUnreadableError,
    forge_current_approvers,
    forge_review_activity,
    nag_decision,
)
from teatree.types import RawAPIDict
from tests._forge_heads import forge_head
from tests._owner_aliases import OwnerNamedCase

_URL = "https://gitlab.example/x/-/merge_requests/1"


@dataclass
class _Host:
    open_state: PrOpenState = PrOpenState.OPEN
    draft: DraftState = DraftState.NOT_DRAFT
    approvals_left: int = 1
    approval_count: int = 0
    activity: Any = field(default_factory=list)
    author: str = "factory-bot"
    head: str = "c" * 40

    def fetch_pr_last_push(self, *, slug: str, pr_id: int) -> dt.datetime:
        return dt.datetime(2026, 11, 2, tzinfo=dt.UTC)

    def current_user(self) -> str:
        return "request-owner"

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        _ = pr_url
        return self.open_state

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        return self.draft

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> dict[str, object]:
        _ = (repo, pr_iid)
        return {
            "count": self.approval_count,
            "approvals_left": self.approvals_left,
            "approved_by": [],
            "unresolved_resolvable": 0,
        }

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        return self.activity

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        return self.author

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = (slug, pr_id)
        if isinstance(self.head, Exception):
            raise self.head
        return self.head


def _note(login: str) -> RawAPIDict:
    return {"author": {"username": login}, "system": False}


def _changes_requested(at: str) -> RawAPIDict:
    return {"author": {"username": "peer"}, "system": True, "body": "requested changes", "created_at": at}


def _pushed(at: str) -> RawAPIDict:
    return {"author": {"username": "factory-bot"}, "system": True, "body": "added 1 commit", "created_at": at}


_PULL = "https://github.com/example-owner/example-repo/pull/7"
_OLD, _NEW = "a" * 40, "c" * 40


def _review(state: str, commit: str = _OLD, *, login: str = "peer", body: str = "") -> RawAPIDict:
    return {"user": {"login": login, "type": "User"}, "state": state, "commit_id": commit, "body": body}


class TestNagDecisionOnGitHubReviews(OwnerNamedCase):
    owner_handle = "request-owner"

    def test_whose_move_it_is_follows_each_reviewer_s_latest_verdict_and_the_live_head(self) -> None:
        cases = {
            "changes requested on the live head: the author's move": (
                _Host(activity=[_review("CHANGES_REQUESTED", _NEW)]),
                NagVerdict.REVIEWED,
            ),
            "changes requested, then a commit pushed: the reviewer's move": (
                _Host(activity=[_review("CHANGES_REQUESTED", _OLD)]),
                NagVerdict.OWED,
            ),
            "changes requested and the head unreadable: no push is assumed": (
                _Host(activity=[_review("CHANGES_REQUESTED", _OLD)], head=RuntimeError("down")),
                NagVerdict.REVIEWED,
            ),
            "changes requested, then approved by the same reviewer: no longer the author's move": (
                _Host(activity=[_review("CHANGES_REQUESTED", _NEW), _review("APPROVED", _NEW)]),
                NagVerdict.OWED,
            ),
            "the change request was dismissed: the reviewer's move": (
                _Host(activity=[_review("DISMISSED", _NEW)]),
                NagVerdict.OWED,
            ),
            "a comment-only review without words: its line comments speak, here none": (
                _Host(activity=[_review("COMMENTED", _NEW)]),
                NagVerdict.OWED,
            ),
            "a comment-only review with words: a comment no thread tracks holds": (
                _Host(activity=[_review("COMMENTED", _NEW, body="why this?")]),
                NagVerdict.REVIEWED,
            ),
        }
        for case, (host, verdict) in cases.items():
            with self.subTest(case=case):
                assert nag_decision(_PULL, host).verdict is verdict

    def test_an_unreadable_latest_review_holds_the_reminder(self) -> None:
        for state in ("", "SUPERSEDED"):
            with self.subTest(state=state):
                host = _Host(activity=[_review("CHANGES_REQUESTED", _NEW), _review(state, _NEW)])
                assert nag_decision(_PULL, host).verdict is NagVerdict.UNREADABLE

    def test_only_a_colleague_approving_the_latest_push_settles_the_reminder(self) -> None:
        for login, commit, expected in (
            ("request-owner", _NEW, NagVerdict.OWED),
            ("reviewer[bot]", _NEW, NagVerdict.OWED),
            ("peer", _OLD, NagVerdict.OWED),
            ("peer", _NEW, NagVerdict.APPROVED),
        ):
            with self.subTest(login=login, commit=commit):
                host = _Host(approval_count=1, approvals_left=0, activity=[_review("APPROVED", commit, login=login)])
                forge_head(_PULL, ForgeHead(_NEW, approved_at_head=True, votes=votes_at_head(host.activity, _NEW)))
                assert nag_decision(_PULL, host).verdict is expected
                assert forge_current_approvers(_PULL, host) == ({"peer"} if expected is NagVerdict.APPROVED else set())

    def test_an_unidentified_vote_alongside_the_owner_holds_the_reminder(self) -> None:
        votes = [_review("APPROVED", _NEW, login=login) for login in ("request-owner", "")]
        host = _Host(approval_count=2, approvals_left=0, activity=votes)
        forge_head(
            _PULL,
            ForgeHead(_NEW, approved_at_head=True, votes=(HeadVote("request-owner", current=True), HeadVote("", None))),
        )
        assert nag_decision(_PULL, host).verdict is NagVerdict.UNREADABLE

        host.activity = votes[:1]
        forge_head(_PULL, ForgeHead(_NEW, approved_at_head=True, votes=(HeadVote("request-owner", current=True),)))
        assert nag_decision(_PULL, host).verdict is NagVerdict.OWED

    def test_a_pending_review_does_not_displace_a_colleagues_approval(self) -> None:
        votes = [_review("APPROVED", _NEW), _review("PENDING", _NEW)]
        host = _Host(approval_count=1, approvals_left=0, activity=votes)
        forge_head(_PULL, ForgeHead(_NEW, approved_at_head=True, votes=votes_at_head(votes, _NEW)))
        assert nag_decision(_PULL, host).verdict is NagVerdict.APPROVED

    def test_an_approval_a_reviewer_took_back_neither_approves_nor_finishes_them(self) -> None:
        host = _Host(activity=[_review("APPROVED", _OLD), _review("CHANGES_REQUESTED", _NEW)])

        assert forge_current_approvers(_PULL, host) == frozenset()
        assert forge_review_activity(_PULL, host) is ForgeReviewActivity.REVIEWED_BY_SOMEONE_ELSE


class TestApproversNeedANamedOwner(TestCase):
    def test_a_colleagues_approval_is_unreadable_while_no_owner_is_named(self) -> None:
        host = _Host(approval_count=1, approvals_left=0, activity=[_review("APPROVED", _NEW)])
        forge_head(_PULL, ForgeHead(_NEW, approved_at_head=True, votes=votes_at_head(host.activity, _NEW)))

        with pytest.raises(ReviewActivityUnreadableError):
            forge_current_approvers(_PULL, host)


class TestNagDecision(OwnerNamedCase):
    owner_handle = "request-owner"

    def test_verdict(self) -> None:
        cases = {
            "nobody acted": (_Host(), NagVerdict.OWED),
            "merged": (_Host(open_state=PrOpenState.MERGED), NagVerdict.MERGED),
            "closed": (_Host(open_state=PrOpenState.CLOSED), NagVerdict.CLOSED),
            "draft": (_Host(draft=DraftState.DRAFT), NagVerdict.DRAFT),
            "approver unknown": (_Host(approvals_left=0, approval_count=1), NagVerdict.UNREADABLE),
            "an approval while another is still needed: the others are reminded": (
                _Host(activity=[{"user": {"login": "peer"}, "state": "APPROVED"}]),
                NagVerdict.OWED,
            ),
            "an open review thread: the author's move": (
                _Host(activity=[{**_note("peer"), "resolvable": True, "resolved": False}]),
                NagVerdict.REVIEWED,
            ),
            "every review thread resolved: the reviewer's move": (
                _Host(activity=[{**_note("peer"), "resolvable": True, "resolved": True}]),
                NagVerdict.OWED,
            ),
            "changes requested and nothing pushed since: the author's move": (
                _Host(activity=[_changes_requested("2026-11-01T10:00:00Z")]),
                NagVerdict.REVIEWED,
            ),
            "changes requested, then a commit pushed: the reviewer's move": (
                _Host(activity=[_changes_requested("2026-11-01T10:00:00Z"), _pushed("2026-11-02T10:00:00Z")]),
                NagVerdict.OWED,
            ),
            "colleague note": (_Host(activity=[_note("peer")]), NagVerdict.REVIEWED),
            "malformed activity": (_Host(activity="not a list"), NagVerdict.UNREADABLE),
            "unreadable author": (_Host(activity=[_note("peer")], author=""), NagVerdict.UNREADABLE),
        }
        for case, (host, verdict) in cases.items():
            with self.subTest(case=case):
                assert nag_decision(_URL, host).verdict is verdict

    def test_an_approver_is_finished(self) -> None:
        host = _Host(
            activity=[
                {
                    **_note("peer"),
                    "system": True,
                    "body": "approved this merge request",
                    "created_at": "2026-11-02T00:00:00Z",
                },
                {"author": {"username": "peer"}, "state": "APPROVED"},
            ]
        )

        forge_head(_URL, ForgeHead(_NEW, approved_at_head=True, votes=(HeadVote("peer", current=True),)))
        assert forge_current_approvers(_URL, host) == {"peer"}

    def test_an_unparsable_url_is_unreadable(self) -> None:
        assert nag_decision("not-a-url", _Host()).verdict is NagVerdict.UNREADABLE

    def test_a_caller_can_ignore_the_owners_notes(self) -> None:
        host = _Host(activity=[_note("the-admin")])

        assert nag_decision(_URL, host).verdict is NagVerdict.REVIEWED
        assert forge_review_activity(_URL, host, also_ignore=["The-Admin"]) is ForgeReviewActivity.NONE

    def test_only_a_persons_approval_is_an_approval(self) -> None:
        by_a_bot = {"author": {"username": "merge-assistant", "bot": True}, "state": "APPROVED"}
        by_a_person = {"author": {"username": "peer"}, "state": "APPROVED"}

        assert forge_review_activity(_URL, _Host(activity=[by_a_bot])) is ForgeReviewActivity.NONE
        assert forge_review_activity(_URL, _Host(activity=[by_a_person])) is ForgeReviewActivity.APPROVED

    def test_a_note_an_agent_wrote_under_a_persons_account_is_no_review(self) -> None:
        automated = {
            "author": {"username": "review-agent"},
            "system": False,
            "body": "Automated review: no blockers.\n<!-- ai-review-head: abc123 -->",
        }

        assert forge_review_activity(_URL, _Host(activity=[automated])) is ForgeReviewActivity.NONE
        assert forge_review_activity(_URL, _Host(activity=[{**automated, "body": "Why this?"}])) is (
            ForgeReviewActivity.REVIEWED_BY_SOMEONE_ELSE
        )

    def test_a_persons_note_with_a_hidden_remark_of_his_own_is_still_his_review(self) -> None:
        remark = {
            "author": {"username": "peer"},
            "system": False,
            "body": "Please split this.\n<!-- remember to check the migration -->",
        }

        assert forge_review_activity(_URL, _Host(activity=[remark])) is ForgeReviewActivity.REVIEWED_BY_SOMEONE_ELSE

    def test_a_note_without_an_author_raises(self) -> None:
        with pytest.raises(ReviewActivityUnreadableError):
            forge_review_activity(_URL, _Host(activity=[{"system": False}]))
