"""A hand-posted comment goes only on an open MR, a live MR-level note also on a merged one, and never twice."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.cli.review import post_impl
from teatree.cli.review.batch_post import InlineNote
from teatree.cli.review.postable_gate import check_still_postable
from teatree.cli.review.service import ReviewService
from teatree.cli.review.todo_gate import InlineAnchor
from tests._send_gate import allow_forge_repos
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture

_ENCODED = "acme%2Fbackend"
_SAME_POINT = "Blocker (one home per concept): `count_tables` is a third copy of the query."
_OUR_THREAD = {
    "id": "d-48",
    "notes": [
        {
            "body": "**Blocking** (one home per concept): `count_tables` is a third copy of the query.",
            "author": {"username": "factory-bot"},
            "position": {"new_path": "tests/_sentinel.py", "new_line": 48},
            "resolved": False,
        }
    ],
}


class _Api:
    base_url = "https://gitlab.com/api/v4"

    def __init__(self, *, state: str = "opened", discussions: list[dict[str, object]] | None = None) -> None:
        self.state = state
        self.discussions = discussions or []

    def get_json(self, endpoint: str) -> dict[str, object]:
        return {"state": self.state}

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        return self.discussions if "/discussions" in endpoint else []

    def current_username(self) -> str:
        return "factory-bot"


def _check(api: _Api, *, file: str = "tests/_sentinel.py", line: int = 48, body: str = "Blocker: x") -> str:
    return check_still_postable(
        api=api, encoded_repo=_ENCODED, mr=7, anchor=InlineAnchor(file=file, line=line), body=body
    )


class TestTheGateReadsTheMrAndItsThreads(TestCase):
    def test_a_merged_mr_refuses_every_post(self) -> None:
        assert "acme/backend!7 is merged, not open" in _check(_Api(state="merged"), file="", line=0)

    def test_an_unreadable_state_refuses_the_post(self) -> None:
        assert "acme/backend!7 could not be read" in _check(_Api(state="weird"))

    def test_our_open_thread_with_the_same_words_is_answered_in_place(self) -> None:
        refusal = _check(_Api(discussions=[_OUR_THREAD]), body=_SAME_POINT, line=52)

        assert "thread d-48 already carries this point" in refusal
        assert "t3 review reply-to-discussion acme/backend 7 d-48" in refusal

    def test_a_colleague_thread_on_the_same_line_does_not_swallow_a_new_point(self) -> None:
        colleague = {**_OUR_THREAD, "notes": [{**_OUR_THREAD["notes"][0], "author": {"username": "carol"}}]}

        assert _check(_Api(discussions=[colleague]), body="Blocker: the lock is never released") == ""

    def test_a_colleagues_open_thread_in_the_same_words_is_answered_in_place(self) -> None:
        colleague = {**_OUR_THREAD, "notes": [{**_OUR_THREAD["notes"][0], "author": {"username": "carol"}}]}

        refusal = _check(_Api(discussions=[colleague]), body=_SAME_POINT)

        assert "thread d-48 already carries this point" in refusal

    def test_an_automation_accounts_thread_in_the_same_words_does_not_stop_the_post(self) -> None:
        automation = {
            **_OUR_THREAD,
            "notes": [{**_OUR_THREAD["notes"][0], "author": {"username": "lint-helper", "bot": True}}],
        }

        assert _check(_Api(discussions=[automation]), body=_SAME_POINT) == ""

    def test_a_new_point_on_the_line_of_our_thread_passes(self) -> None:
        assert _check(_Api(discussions=[_OUR_THREAD]), body="Blocker: the lock is never released") == ""

    def test_our_thread_counts_whatever_the_case_of_the_login(self) -> None:
        upper = {**_OUR_THREAD, "notes": [{**_OUR_THREAD["notes"][0], "author": {"username": "Factory-Bot"}}]}

        assert "already carries" in _check(_Api(discussions=[upper]), body=_SAME_POINT)


class _MergedApi(_Api):
    def __init__(self, state: str = "merged") -> None:
        super().__init__(state=state)
        self.writes: list[str] = []

    def post_json(self, endpoint: str, payload: object) -> dict[str, object]:
        self.writes.append(endpoint)
        return {"id": 1}

    def post_status(self, endpoint: str) -> int:
        self.writes.append(endpoint)
        return 204


class TestEveryHandDoorRefusesAMergedMr(TestCase):
    @pytest.fixture(autouse=True)
    def _service(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seed_permitting_posture()
        self.api = _MergedApi()
        self.service = ReviewService(token="t")
        monkeypatch.setattr(self.service, "_get_api", lambda: self.api)

    def test_a_comment_is_refused_by_the_gate_chain(self) -> None:
        message, code = self.service.post_draft_note("acme/backend", 7, "the lock is never released")

        assert (code, self.api.writes) == (1, [])
        assert "is merged, not open" in message

    def test_a_reply_is_refused(self) -> None:
        message, code = self.service.reply_to_discussion("acme/backend", 7, "d-48", "fixed at the new head")

        assert (code, self.api.writes) == (1, [])
        assert "is merged, not open" in message

    def test_publishing_the_drafts_is_refused(self) -> None:
        message, code = self.service.publish_draft_notes("acme/backend", 7)

        assert (code, self.api.writes) == (1, [])
        assert "is merged, not open" in message


class TestAPostMergeNoteIsTheOneWriteAMergedMrTakes(TestCase):
    @pytest.fixture(autouse=True)
    def _service(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seed_permitting_posture()
        allow_forge_repos("acme/backend")
        monkeypatch.setattr(post_impl, "notify_review_after_receipt", lambda *_args, **_kwargs: None)
        self.api = _MergedApi()
        self.service = ReviewService(token="t")
        monkeypatch.setattr(self.service, "_get_api", lambda: self.api)

    def _post(self, state: str, *, file: str = "", line: int = 0) -> tuple[str, int]:
        self.api = _MergedApi(state=state)
        return self.service.post_comment(
            "acme/backend", 7, "Follow-up review of 0badc0de: no problems found.", file=file, line=line, live=True
        )

    def test_a_live_note_on_a_merged_mr_is_written(self) -> None:
        message, code = self._post("merged")

        assert (code, self.api.writes) == (0, ["projects/acme%2Fbackend/merge_requests/7/notes"]), message

    def test_a_live_note_on_a_closed_mr_is_refused(self) -> None:
        message, code = self._post("closed")

        assert (code, self.api.writes) == (1, [])
        assert "is closed, not open" in message

    def test_a_live_note_on_an_unread_state_is_refused(self) -> None:
        message, code = self._post("weird")

        assert (code, self.api.writes) == (1, [])
        assert "could not be read" in message

    def test_a_batch_of_merge_request_level_notes_on_a_merged_mr_is_written(self) -> None:
        self.api = _MergedApi()

        message, code = self.service.post_comments(
            "acme/backend", 7, [InlineNote(note="Follow-up review of 0badc0de: no problems found.")], live=True
        )

        assert (code, self.api.writes) == (0, ["projects/acme%2Fbackend/merge_requests/7/notes"]), message

    def test_a_batch_with_an_inline_note_on_a_merged_mr_writes_nothing(self) -> None:
        self.api = _MergedApi()
        notes = [InlineNote(note="Nit: the helper name could say what it returns.", file="tests/_sentinel.py", line=48)]

        message, code = self.service.post_comments("acme/backend", 7, notes, live=True)

        assert (code, self.api.writes) == (1, [])
        assert "is merged, not open" in message

    def test_an_inline_live_note_on_a_merged_mr_is_refused(self) -> None:
        message, code = self._post("merged", file="tests/_sentinel.py", line=48)

        assert (code, self.api.writes) == (1, [])
        assert "is merged, not open" in message


class _RecordingApi(_Api):
    def __init__(self) -> None:
        super().__init__()
        self.bodies: list[str] = []

    def post_json(self, endpoint: str, payload: dict[str, str]) -> dict[str, object]:
        self.bodies.append(payload["body"])
        return {"id": 1}


@pytest.mark.parametrize(
    ("note", "posted"),
    [
        ("**Nit**: rename the helper", "Nit: rename the helper"),
        ("Blocker: Blocker: x", "x"),
        ("**Suggestion**: change the default", "change the default"),
        ("HIGH: report the error", "report the error"),
        ("plain", "plain"),
    ],
)
def test_a_hand_post_writes_its_label_once(note: str, posted: str) -> None:
    api = _RecordingApi()
    service = SimpleNamespace(_get_api=lambda: api, _resolve_base_url=lambda: "https://gitlab.com/api/v4")
    with (
        patch.object(post_impl, "verify_note_landed"),
        patch.object(post_impl, "record_note_claim"),
        patch.object(post_impl, "notify_review_after_receipt"),
    ):
        post_impl.post_comment_impl(service, "acme/backend", 7, note, file="", line=0)

    assert api.bodies == [posted]
