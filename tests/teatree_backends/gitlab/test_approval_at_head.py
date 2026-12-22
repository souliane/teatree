"""Approved at the head means an approval given after the last push to that head, read from GitLab's own API."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest

from teatree.backends.gitlab import approval_at_head
from teatree.backends.gitlab.approval_at_head import read_forge_head
from teatree.core.publishing.forge_head import ForgeHead, ForgeHeadUnreadableError, HeadVote, register_forge_head_reader
from teatree.core.review.nag_owed import NagVerdict, review_ask_decision
from teatree.types import RawAPIDict
from tests._owner_aliases import register_owner_aliases
from tests.teatree_core.review.test_nag_owed import _Host

if TYPE_CHECKING:
    from teatree.backends.gitlab.http_client import GitLabHTTPClient

PROJECT = "team/project"
IID = 60
BASE = "projects/team%2Fproject/merge_requests/60"
HEAD = "b" * 40
OLD_HEAD = "a" * 40


def _approval_note(at: str, by: str = "colleague") -> RawAPIDict:
    return {"system": True, "body": "approved this merge request", "created_at": at, "author": {"username": by}}


@dataclass
class FakeGitLab:
    approved_by: list[RawAPIDict] = field(default_factory=lambda: [{"user": {"username": "colleague"}}])
    approvals_left: int = 0
    notes: list[RawAPIDict] = field(default_factory=list)
    versions: list[RawAPIDict] = field(
        default_factory=lambda: [
            {"head_commit_sha": OLD_HEAD, "created_at": "2026-11-18T09:00:00+00:00"},
            {"head_commit_sha": HEAD, "created_at": "2026-11-18T10:00:00+00:00"},
        ]
    )
    sha: str = HEAD
    author: str = "alice"
    state: str = "opened"
    approvals: RawAPIDict | None = None
    reads: list[str] = field(default_factory=list)
    base_url: str = "https://gitlab.example.com/api/v4"

    def get_json(self, endpoint: str) -> RawAPIDict:
        self.reads.append(endpoint)
        if endpoint == BASE:
            return {"sha": self.sha, "author": {"username": self.author}, "state": self.state}
        assert endpoint == f"{BASE}/approvals", endpoint
        if self.approvals is not None:
            return self.approvals
        return {"approved_by": self.approved_by, "approvals_left": self.approvals_left}

    notes_fail: Exception | None = None
    discussions: list[RawAPIDict] = field(default_factory=list)
    discussions_fail: Exception | None = None

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[RawAPIDict]:
        if endpoint.startswith(f"{BASE}/versions"):
            return self.versions
        if endpoint.startswith(f"{BASE}/discussions"):
            assert require_list, "the threads decide the question mark, so a non-list answer must not read as none"
            if self.discussions_fail is not None:
                raise self.discussions_fail
            return self.discussions
        assert endpoint.startswith(f"{BASE}/notes"), endpoint
        assert require_list, "the notes decide the question mark, so a non-list answer must not read as none"
        if self.notes_fail is not None:
            raise self.notes_fail
        return self.notes


def _read(forge: FakeGitLab) -> ForgeHead:
    return read_forge_head(
        cast("GitLabHTTPClient", forge), PROJECT, IID, factory_logins=("Factory-Bot",), own_logins={"factory-bot"}
    )


def _note(
    at: str,
    by: str = "Factory-Bot",
    *,
    system: bool = False,
    kind: str | None = None,
    body: str = "Please rename this.",
) -> RawAPIDict:
    return {"system": system, "body": body, "created_at": at, "author": {"username": by}, "type": kind}


_AFTER_PUSH = "2026-11-18T10:05:00+00:00"


_BLOCKER = "Blocker: the total is wrong for an empty basket."


def _discussion(by: str = "Factory-Bot", *, resolved: bool = False, path: str = "app.py") -> RawAPIDict:
    note = {"id": 5, "body": _BLOCKER, "author": {"username": by}, "resolved": resolved}
    return {"id": "d1", "notes": [{**note, "position": {"new_path": path, "new_line": 3}} if path else note]}


@pytest.mark.parametrize(
    ("discussion", "ours", "is_open", "file"),
    [
        (_discussion(), True, True, "app.py"),
        (_discussion(resolved=True), True, False, "app.py"),
        (_discussion(by="colleague"), False, True, "app.py"),
        (_discussion(path=""), True, True, ""),
    ],
    ids=["our open thread", "our resolved thread", "a colleague's thread", "our summary note"],
)
def test_the_threads_of_the_merge_request_are_read_whenever_they_were_posted(
    discussion: RawAPIDict, *, ours: bool, is_open: bool, file: str
) -> None:
    forge = FakeGitLab(approvals_left=1, discussions=[discussion])

    threads = _read(forge).threads
    assert threads is not None
    (thread,) = threads

    assert (thread.ours, thread.is_open, thread.file, thread.label) == (ours, is_open, file, "blocker")


def test_our_own_approval_after_the_push_is_ours_at_the_head() -> None:
    forge = FakeGitLab(
        approved_by=[{"user": {"username": "factory-bot"}}], notes=[_approval_note(_AFTER_PUSH, by="factory-bot")]
    )

    assert _read(forge).own_approval_at_head


def test_a_colleagues_approval_is_not_ours() -> None:
    assert not _read(FakeGitLab(notes=[_approval_note(_AFTER_PUSH)])).own_approval_at_head


def test_an_approval_given_after_the_last_push_is_approved_at_the_head() -> None:
    forge = FakeGitLab(notes=[_approval_note("2026-11-18T10:05:00+00:00")])

    assert _read(forge) == ForgeHead(HEAD, approved_at_head=True, votes=(HeadVote("colleague", current=True),))


def test_an_approval_gitlab_kept_across_a_later_push_is_not_approved_at_the_head() -> None:
    forge = FakeGitLab(notes=[_approval_note("2026-11-18T09:30:00+00:00")])

    assert _read(forge) == ForgeHead(HEAD, approved_at_head=False, votes=(HeadVote("colleague", current=False),))


def _approved_by(login: str, at: str = "2026-11-18T10:01:00+00:00") -> list[RawAPIDict]:
    return [{"user": {"username": login}, "approved_at": at}]


def test_the_factorys_approval_of_a_colleagues_merge_request_counts() -> None:
    assert _read(FakeGitLab(approved_by=_approved_by("factory-bot"))).approved_at_head is True


def test_the_factorys_approval_of_its_own_merge_request_does_not_count() -> None:
    assert _read(FakeGitLab(author="factory-bot", approved_by=_approved_by("factory-bot"))).approved_at_head is False


def test_a_colleagues_approval_of_the_factorys_merge_request_counts() -> None:
    assert _read(FakeGitLab(author="factory-bot", approved_by=_approved_by("colleague"))).approved_at_head is True


@pytest.mark.parametrize(
    "approver",
    [{"username": "renovate-bot"}, {"username": "ci-runner", "bot": True}],
    ids=["named-bot", "flagged-bot"],
)
def test_an_approval_by_another_automation_account_never_counts(approver: RawAPIDict) -> None:
    forge = FakeGitLab(approved_by=[{"user": approver, "approved_at": "2026-11-18T10:01:00+00:00"}])

    assert _read(forge).approved_at_head is False


def test_the_authors_own_approval_never_counts() -> None:
    assert _read(FakeGitLab(author="Alice", approved_by=_approved_by("alice"))).approved_at_head is False


@pytest.mark.usefixtures("db")
class TestReminderApprovalDates:
    @pytest.mark.parametrize(("at", "verdict"), [("09:59", NagVerdict.OWED), ("10:01", NagVerdict.APPROVED)])
    def test_a_reminder_reads_the_vote_time_even_without_an_approval_note(self, at: str, verdict: NagVerdict) -> None:
        forge = FakeGitLab(approved_by=_approved_by("colleague", at=f"2026-11-18T{at}:00+00:00"))
        host = _Host(
            approvals_left=0, approval_count=1, activity=[{"author": {"username": "colleague"}, "state": "APPROVED"}]
        )
        register_forge_head_reader(lambda _url: _read(forge))
        register_owner_aliases("request-owner")
        assert review_ask_decision(MR_URL, host).verdict is verdict


def test_gitlabs_own_approval_time_before_the_last_push_never_counts() -> None:
    stale = _approved_by("colleague", at="2026-11-18T09:59:00+00:00")

    assert _read(FakeGitLab(approved_by=stale)).approved_at_head is False


def test_a_merge_request_still_needing_approvals_is_not_approved() -> None:
    forge = FakeGitLab(approvals_left=1, notes=[_approval_note("2026-11-18T10:05:00+00:00")])

    assert _read(forge).approved_at_head is False


@pytest.mark.parametrize(
    ("forge", "reason"),
    [
        (FakeGitLab(sha=""), "names no head commit"),
        (FakeGitLab(versions=[]), "no push of the head"),
    ],
)
def test_a_head_gitlab_does_not_show_is_unreadable_not_unapproved(forge: FakeGitLab, reason: str) -> None:
    with pytest.raises(ForgeHeadUnreadableError, match=reason):
        _read(forge)


@pytest.mark.parametrize(
    "approvals",
    [
        {"approved_by": [{"user": {"username": "colleague"}}]},
        {"approved_by": [{"user": {"username": "colleague"}}], "approvals_left": None},
        {"approvals_left": 0},
        {"approved_by": [{"user": {"username": "colleague"}}], "approvals_left": -1},
        {"approved_by": [{"user": {"username": "colleague"}}, {"user": {}}], "approvals_left": 0},
    ],
    ids=["approvals_left missing", "approvals_left null", "approved_by missing", "negative", "unidentified voter"],
)
def test_a_malformed_approvals_answer_reads_as_not_approved(approvals: RawAPIDict) -> None:
    forge = FakeGitLab(approvals=approvals, notes=[_approval_note("2026-11-18T10:05:00+00:00")])

    votes = (HeadVote("colleague", current=True),) if approvals.get("approved_by") else ()
    if len(approvals.get("approved_by", [])) == 2:
        votes += (HeadVote("", current=None),)
    assert _read(forge) == ForgeHead(HEAD, approved_at_head=False, votes=votes)


MR_URL = f"https://gitlab.example.com/{PROJECT}/-/merge_requests/{IID}"
NEW_HEAD = "c" * 40


def _read_url_through(forge: FakeGitLab) -> list[ForgeHead]:
    with (
        patch.object(approval_at_head, "resolve_url_token"),
        patch.object(approval_at_head, "gitlab_api_for", return_value=forge),
        patch.object(approval_at_head, "declared_identities_for_url", return_value=("Factory-Bot",)),
    ):
        return [approval_at_head.forge_head_for_url(MR_URL) for _ in range(3)]


def test_reads_of_one_placement_reread_the_head_and_reuse_the_approval_answer() -> None:
    forge = FakeGitLab(notes=[_approval_note("2026-11-18T10:05:00+00:00")])

    assert (
        _read_url_through(forge)
        == [ForgeHead(HEAD, approved_at_head=True, votes=(HeadVote("colleague", current=True),))] * 3
    )
    assert forge.reads.count(BASE) == 3
    assert forge.reads.count(f"{BASE}/approvals") == 1


def test_a_push_inside_the_reuse_window_is_judged_at_the_new_head() -> None:
    forge = FakeGitLab(notes=[_approval_note("2026-11-18T10:05:00+00:00")])
    assert _read_url_through(forge)[0] == ForgeHead(
        HEAD, approved_at_head=True, votes=(HeadVote("colleague", current=True),)
    )

    forge.sha = NEW_HEAD
    forge.versions = [*forge.versions, {"head_commit_sha": NEW_HEAD, "created_at": "2026-11-18T11:00:00+00:00"}]

    assert _read_url_through(forge)[0] == ForgeHead(
        NEW_HEAD, approved_at_head=False, votes=(HeadVote("colleague", current=False),)
    )


def test_a_merge_inside_the_reuse_window_is_read_at_once() -> None:
    forge = FakeGitLab(notes=[_approval_note("2026-11-18T10:05:00+00:00")])
    assert _read_url_through(forge)[0] == ForgeHead(
        HEAD, approved_at_head=True, votes=(HeadVote("colleague", current=True),)
    )

    forge.state = "merged"

    assert (
        _read_url_through(forge)
        == [ForgeHead(HEAD, approved_at_head=True, merged=True, votes=(HeadVote("colleague", current=True),))] * 3
    )


@pytest.mark.parametrize(
    "failure",
    [TypeError("non-list page"), ValueError("exceeded the pagination limit")],
    ids=["not a list", "page cap"],
)
def test_threads_gitlab_did_not_answer_in_full_are_unknown(failure: Exception) -> None:
    forge = FakeGitLab(approvals_left=1, discussions_fail=failure)

    assert _read(forge).threads is None


def test_a_head_whose_push_is_not_listed_keeps_the_head_readable_when_nothing_is_approved() -> None:
    forge = FakeGitLab(approvals_left=1, versions=[], notes=[_note(_AFTER_PUSH)])

    assert _read(forge) == ForgeHead(HEAD, approved_at_head=False, votes=(HeadVote("colleague", current=None),))
