import os
from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest

from teatree.core.gates.privacy_gate import PrivacyGateResult, PrivacyMatch
from teatree.deployment_mode import MODE_SETTING
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, notes
from teatree.merge_gates.merge_gate_note import MARKER, publish_gate_note, render_gate_note, upsert_gate_note
from teatree.merge_gates.merge_gates import Gate, GateRow, GateState, MergeGates
from tests._factory_label_forge_kit import BILLINGAPI
from tests._project_audience_kit import OWNER, project_seen_by

_URL = f"https://gitlab.com/{BILLINGAPI}/-/merge_requests/99"
_PROJECT = BILLINGAPI
_NOTES = f"projects/{quote(BILLINGAPI, safe='')}/merge_requests/99/notes"
_HEAD = "c0ffee1234567890c0ffee1234567890c0ffee12"
_BOT = "factory-bot"
_STRANGER = "someone-else"


class _FakeClient:
    def __init__(self, *, login: str = _BOT, drop_writes: bool = False) -> None:
        self.login = login
        self.drop_writes = drop_writes
        self.stored: list[dict[str, object]] = []
        self.writes: list[tuple[str, str]] = []
        self.token_owner_reads = 0

    def get_json(self, endpoint: str) -> dict[str, object]:
        assert endpoint == "user"
        self.token_owner_reads += 1
        return {"username": self.login}

    def get_json_paginated(self, endpoint: str) -> list[dict[str, object]]:
        assert endpoint.startswith(_NOTES)
        return self.stored

    def post_json(self, endpoint: str, payload: dict[str, str]) -> dict[str, object]:
        assert endpoint == _NOTES
        self.writes.append(("POST", payload["body"]))
        note = {"id": 500 + len(self.stored), "body": payload["body"], "author": {"username": self.login}}
        if not self.drop_writes:
            self.stored.append(note)
        return note

    def put_json(self, endpoint: str, payload: dict[str, str]) -> dict[str, object]:
        note_id = int(endpoint.rsplit("/", 1)[1])
        self.writes.append(("PUT", payload["body"]))
        note = next(note for note in self.stored if note["id"] == note_id)
        if not self.drop_writes:
            note["body"] = payload["body"]
        return note


def _gates(*, critic: GateState = GateState.MISSING) -> MergeGates:
    return MergeGates(
        head=_HEAD,
        rows=(
            GateRow(Gate.BRANCH, GateState.MET, "current with main"),
            GateRow(Gate.CI, GateState.WAITING, "the pipeline is still running"),
            GateRow(Gate.CRITIC, critic, "no verdict at c0ffee12"),
            GateRow(Gate.APPROVAL, GateState.MET),
            GateRow(Gate.CLEAR, GateState.MISSING),
        ),
    )


def _stranger_note() -> dict[str, object]:
    return {"id": 1, "body": f"{MARKER}\nMerge gates at `deadbeef`", "author": {"username": _STRANGER}}


def _merge_request(client: _FakeClient) -> GitLabMergeRequest:
    return GitLabMergeRequest(url=_URL, project=_PROJECT, iid=99, client=client)  # ty: ignore[invalid-argument-type]


@pytest.fixture(autouse=True)
def _bot_declared_and_private_repo():
    with (
        patch("teatree.merge_gates.merge_gate_note.declared_identities_for_url", return_value=(_BOT,)),
        patch(
            "teatree.merge_gates.merge_gate_note.scan_outbound_text",
            side_effect=lambda **kw: PrivacyGateResult(target_repo=kw["target_repo"], is_public=False),
        ),
    ):
        yield


def test_the_first_scan_posts_one_note_listing_every_gate_at_the_head() -> None:
    client = _FakeClient()

    result = upsert_gate_note(_merge_request(client), _gates(), "critic armed at c0ffee12")

    assert result.outcome == "note_written"
    [(verb, body)] = client.writes
    assert verb == "POST"
    assert body.startswith(MARKER)
    for line in (
        "c0ffee12",
        "branch current: met",
        "CI green: waiting",
        "merge critic: missing",
        "owner approval: met",
        "CLEAR: missing",
        "critic armed at c0ffee12",
        "approved does not mean mergeable",
    ):
        assert line in body


def test_a_scan_reads_the_token_owner_once_however_often_it_reads_the_note() -> None:
    client = _FakeClient()

    upsert_gate_note(_merge_request(client), _gates(), "critic armed at c0ffee12")

    assert client.token_owner_reads == 1


def test_a_rescan_with_nothing_changed_writes_nothing() -> None:
    client = _FakeClient()
    upsert_gate_note(_merge_request(client), _gates(), "critic armed at c0ffee12")

    result = upsert_gate_note(_merge_request(client), _gates(), "critic armed at c0ffee12")

    assert result.outcome == "note_unchanged"
    assert len(client.writes) == 1


def test_a_decision_with_a_line_start_slash_is_stored_escaped_and_a_rescan_still_writes_nothing() -> None:
    client = _FakeClient()
    decision = "critic armed\n/close"
    upsert_gate_note(_merge_request(client), _gates(), decision)

    result = upsert_gate_note(_merge_request(client), _gates(), decision)

    assert result.outcome == "note_unchanged"
    [(_, body)] = client.writes
    assert "\n\\/close" in body


def test_a_marker_note_by_someone_else_is_never_read_as_the_gate_note() -> None:
    client = _FakeClient()
    client.stored.append(_stranger_note())
    upsert_gate_note(_merge_request(client), _gates(), "")
    own = client.stored[1]

    assert _merge_request(client).gate_note(_STRANGER) is client.stored[0]
    assert _merge_request(client).gate_note(_BOT) is own


def test_a_change_edits_the_factorys_own_note_never_a_marker_note_by_someone_else_listed_before_it() -> None:
    client = _FakeClient()
    client.stored.append(_stranger_note())
    stranger_body = client.stored[0]["body"]
    first = upsert_gate_note(_merge_request(client), _gates(), "")
    own_id = client.stored[1]["id"]

    result = upsert_gate_note(_merge_request(client), _gates(critic=GateState.MET), "")

    assert first.outcome == "note_written"
    assert result.outcome == "note_written"
    assert [verb for verb, _ in client.writes] == ["POST", "PUT"]
    assert client.stored[0]["body"] == stranger_body
    assert client.stored[1]["id"] == own_id
    assert "merge critic: met" in str(client.stored[1]["body"])


def test_a_credential_that_is_not_a_declared_bot_posts_nothing() -> None:
    client = _FakeClient(login="the-owner")

    result = upsert_gate_note(_merge_request(client), _gates(), "")

    assert result.outcome == "note_unposted"
    assert "the-owner" in result.detail
    assert client.writes == []


def test_stealth_posts_no_note_even_with_a_declared_bot() -> None:
    client = _FakeClient()

    with patch.dict(os.environ, {MODE_SETTING: "personal"}):
        result = upsert_gate_note(_merge_request(client), _gates(), "")

    assert (result.outcome, client.writes, client.token_owner_reads) == ("note_unposted", [], 0)


def test_stealth_posts_the_note_on_a_project_its_person_alone_sees() -> None:
    client = _FakeClient()

    with (
        patch.dict(os.environ, {MODE_SETTING: "personal"}),
        project_seen_by(OWNER, project=_PROJECT, site="https://gitlab.com"),
    ):
        result = upsert_gate_note(_merge_request(client), _gates(), "")

    assert (result.outcome, len(client.writes)) == ("note_written", 1)


def test_a_privacy_refusal_posts_nothing() -> None:
    client = _FakeClient()
    refused = PrivacyGateResult(
        target_repo=_PROJECT,
        is_public=True,
        matches=(PrivacyMatch(pattern_name="generic:email", position=3, matched_text="x"),),
    )

    with patch("teatree.merge_gates.merge_gate_note.scan_outbound_text", return_value=refused):
        result = upsert_gate_note(_merge_request(client), _gates(), "")

    assert result.outcome == "note_refused"
    assert "privacy gate refused" in result.detail
    assert client.writes == []


def test_a_write_the_forge_did_not_keep_is_reported_not_assumed() -> None:
    client = _FakeClient(drop_writes=True)

    result = upsert_gate_note(_merge_request(client), _gates(), "")

    assert result.outcome == "note_mismatch"


_MARKER_NOTE = {
    "notes": [
        {
            "author": {"username": "someone-unrecognised"},
            "created_at": "2026-10-05T10:00:00Z",
            "system": False,
            "resolvable": True,
            "resolved": False,
            "body": f"{MARKER}\nMerge gates at `c0ffee12`",
        }
    ]
}


def test_the_marker_note_is_never_a_note_a_reader_sees() -> None:
    assert list(notes([_MARKER_NOTE])) == []


def test_the_note_lists_who_did_what_after_the_gates() -> None:
    gates = MergeGates(head=_HEAD, rows=(), attribution=("Requested by gitlab:bo", "Merged by gitlab:amy (1)"))

    body = render_gate_note(gates, "")

    assert "Who did what:\n- Requested by gitlab:bo\n- Merged by gitlab:amy (1)\n\nLast decision: none" in body


@pytest.mark.parametrize("status", [400, 401, 403])
def test_a_permanent_summary_failure_is_not_replayed(status: int) -> None:
    client = _FakeClient()
    request = httpx.Request("GET", "https://gitlab.example/api/user")
    response = httpx.Response(status, request=request)
    failure = httpx.HTTPStatusError("refused", request=request, response=response)
    with patch.object(client, "get_json", side_effect=failure) as attempted:
        result = publish_gate_note(_merge_request(client), _gates(), "")

    assert result.outcome == "note_failed"
    attempted.assert_called_once()
    assert client.writes == []


def test_a_privacy_refusal_is_not_replayed_as_a_transient_summary_failure() -> None:
    client = _FakeClient()
    refusal = PrivacyGateResult(
        target_repo=_PROJECT,
        is_public=True,
        matches=(PrivacyMatch(pattern_name="generic:email", position=3, matched_text="x"),),
    )
    with patch("teatree.merge_gates.merge_gate_note.scan_outbound_text", return_value=refusal) as checked:
        result = publish_gate_note(_merge_request(client), _gates(), "")

    assert result.outcome == "note_refused"
    checked.assert_called_once()
    assert client.writes == []
