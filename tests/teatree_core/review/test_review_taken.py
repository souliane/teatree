"""The scanner's forge probe answers with the start decision's forge rule: a person's note or approval takes it."""

from collections.abc import Sequence

import pytest

from teatree.config import cold_reader
from teatree.core.review.review_taken import ReviewTaken, review_taken_by_other
from teatree.types import RawAPIDict

MR = "https://gitlab.com/acme/app/-/merge_requests/7"
SELF = ("alice", "factory-bot")
AUTHOR = "dana"


class _Host:
    def __init__(self, *, activity: Sequence[RawAPIDict] = (), raises: Exception | None = None) -> None:
        self._activity = list(activity)
        self._raises = raises

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        if self._raises is not None:
            raise self._raises
        return list(self._activity)

    @staticmethod
    def get_pr_author(*, pr_url: str) -> str:
        _ = pr_url
        return AUTHOR


def _note(author: str, *, system: bool = False, bot: bool = False) -> RawAPIDict:
    return {"system": system, "author": {"username": author, "bot": bot}, "body": "looks off"}


def _approval(author: str, *, bot: bool = False) -> RawAPIDict:
    return {"author": {"username": author, "bot": bot}, "state": "APPROVED"}


def _taken(*activity: RawAPIDict, identities: tuple[str, ...] = SELF) -> ReviewTaken:
    return review_taken_by_other(MR, self_identities=identities, host=_Host(activity=activity))


class TestReviewTakenByOther:
    def test_a_colleagues_note_takes_the_review(self) -> None:
        assert _taken(_note("bob")) is ReviewTaken.TAKEN

    @pytest.mark.parametrize(
        "note",
        [
            _note("alice"),
            _note("factory-bot"),
            _note(AUTHOR),
            _note("bob", system=True),
            _note("project_42_bot_9f8e"),
            _note("helper", bot=True),
            {"user": {"login": "dependabot[bot]", "type": "Bot"}, "body": "bump"},
        ],
        ids=["owner", "own-bot", "author", "system", "token-bot", "forge-bot", "github-bot"],
    )
    def test_a_note_by_ourselves_the_author_or_automation_does_not(self, note: RawAPIDict) -> None:
        assert _taken(note) is ReviewTaken.FREE

    def test_a_github_persons_comment_takes_the_review(self) -> None:
        assert _taken({"user": {"login": "carol", "type": "User"}, "body": "nit"}) is ReviewTaken.TAKEN

    def test_own_notes_match_whatever_the_login_case(self) -> None:
        assert _taken(_note("ALICE"), identities=("alice",)) is ReviewTaken.FREE

    def test_a_declared_bot_note_does_not_take_the_review(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cold_reader, "mapping_setting", lambda _key: {"gitlab.com": ["Declared-Helper"]})
        assert _taken(_note("declared-helper"), identities=("alice",)) is ReviewTaken.FREE

    def test_a_persons_approval_takes_the_review_even_the_owners(self) -> None:
        assert _taken(_approval("alice")) is ReviewTaken.TAKEN

    def test_a_bots_approval_does_not(self) -> None:
        assert _taken(_approval("merge-assistant", bot=True)) is ReviewTaken.FREE

    def test_read_error_is_unknown_not_free(self) -> None:
        host = _Host(raises=RuntimeError("forge down"))
        assert review_taken_by_other(MR, self_identities=SELF, host=host) is ReviewTaken.UNKNOWN

    def test_unparseable_url_is_unknown(self) -> None:
        assert review_taken_by_other("https://example.com/x", self_identities=SELF, host=_Host()) is ReviewTaken.UNKNOWN

    def test_no_host_is_unknown(self) -> None:
        assert review_taken_by_other(MR, self_identities=SELF, host=None) is ReviewTaken.UNKNOWN
