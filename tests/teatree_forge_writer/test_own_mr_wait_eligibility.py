# test-path: cross-cutting — the own merge-request scanner's waits, read through the GitLab client and scan deadline.
import time
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.utils import timezone

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.review.nag_owed import APPROVAL_NOTE
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.loop.scanners.scan_deadline import scanner_deadline
from tests._fake_gitlab_merge_request import AFTER_PUSH, HEAD, FakeMergeRequest, colleague_note
from tests.teatree_forge_writer.test_own_mr_merge import _OWNER_MR, _doctor, _ScannerHarness

pytestmark = pytest.mark.usefixtures("factory_scene")


class TestApprovalObservations(_ScannerHarness):
    def test_partial_approval_read_preserves_age_until_a_confirmed_withdrawal(self) -> None:
        self._owner_mr(threads=[colleague_note(resolved=False)])
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=49)):
            assert self._scan() == ["factory_followup.waiting"]
        assert _OWNER_MR in _doctor()

        with patch.object(FakeMergeRequest, "approvals", return_value={}):
            assert self._scan() == ["factory_followup.waiting"]
        assert _OWNER_MR in _doctor()

        self.merge_requests[_OWNER_MR].approvers.clear()
        assert self._scan() == ["factory_followup.waiting"]
        assert _OWNER_MR not in _doctor()

    def test_an_approval_read_after_the_head_moves_cannot_start_a_wait(self) -> None:
        self._owner_mr(threads=[colleague_note(resolved=False)])
        detail = self.merge_requests[_OWNER_MR].detail()
        moved = {**detail, "sha": "b" * 40}
        with patch.object(FakeMergeRequest, "detail", side_effect=[detail, *([moved] * 16)]):
            [signal] = self._signals()
        assert signal.kind == "factory_followup.waiting"
        assert signal.payload.get("approved_green") is None

    def test_missing_approval_dates_preserve_the_wait_age(self) -> None:
        user = {"username": "a-colleague"}
        thread = colleague_note(resolved=False)
        approval_note = {"author": user, "system": True, "body": APPROVAL_NOTE, "created_at": AFTER_PUSH}
        self._owner_mr(approvers=[{"user": user}])
        reply = [thread, {"notes": [approval_note]}]
        client = GitLabHTTPClient(token="test", base_url="https://gitlab.com/api/v4")
        live = GitLabMergeRequest(_OWNER_MR, "example-group/example-client", 47, client)

        def get(url: str, **_kwargs: object) -> httpx.Response:
            return httpx.Response(200, json=reply, request=httpx.Request("GET", url))

        with (
            patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(get)),
            patch.object(FakeMergeRequest, "discussions", lambda _: live.discussions()),
        ):
            with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=49)):
                assert self._scan() == ["factory_followup.waiting"]
            assert _OWNER_MR in _doctor()
            for missing_note in ({"id": "approval-thread"}, {"notes": []}):
                with self.subTest(discussion=missing_note):
                    reply[1] = missing_note
                    assert self._scan() == ["factory_followup.waiting"]
                    assert _OWNER_MR in _doctor()

    def test_approval_and_the_merge_judge_agree_on_a_head_in_diff_refs(self) -> None:
        self._owner_mr(threads=[colleague_note(resolved=False)])
        detail = self.merge_requests[_OWNER_MR].detail()
        del detail["sha"]
        detail["diff_refs"] = {"head_sha": HEAD}

        with patch.object(FakeMergeRequest, "detail", return_value=detail):
            [signal] = self._signals()

        assert signal.payload["head_sha"] == HEAD
        assert signal.payload["approved_green"] is True
        assert "unresolved" in str(signal.payload["status"])

    def test_a_partial_live_detail_cannot_replace_the_listed_head_or_release_the_merge(self) -> None:
        self._owner_mr()
        detail = self.merge_requests[_OWNER_MR].detail()
        del detail["draft"]
        detail["sha"] = "b" * 40

        with patch.object(FakeMergeRequest, "detail", return_value=detail):
            [signal] = self._signals()

        assert signal.kind == "factory_followup.waiting"
        assert signal.payload["head_sha"] == HEAD
        assert "unreadable" in str(signal.payload["status"])
        assert not self.keystone.clears

    def test_a_listing_without_a_head_keeps_the_detail_head_as_unconfirmed_evidence(self) -> None:
        self._owner_mr()
        detail = self.merge_requests[_OWNER_MR].detail()
        del detail["draft"]
        detail["sha"] = "b" * 40

        with patch.object(FakeMergeRequest, "detail", return_value=detail):
            [signal] = self._signals(listed_head="")

        assert signal.kind == "factory_followup.waiting"
        assert (signal.payload["head_sha"], signal.payload["head_confirmed"]) == ("b" * 40, False)
        assert not self.keystone.clears

    def test_a_stale_listing_cannot_retire_a_confirmed_wait(self) -> None:
        current = "b" * 40
        self._owner_mr(head=current, threads=[colleague_note(resolved=False)])
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(hours=49)):
            [first] = self._signals()
        assert first.payload["head_sha"] == current
        assert current[:12] in _doctor()

        with scanner_deadline(time.monotonic() - 1):
            [skipped] = self._signals()
        assert skipped.payload["head_sha"] == HEAD
        assert current[:12] in _doctor()

        with patch.object(FakeMergeRequest, "detail", side_effect=httpx.ConnectError("offline")):
            [unreadable] = self._signals()
        assert unreadable.payload["head_sha"] == HEAD
        assert current[:12] in _doctor()

        self.merge_requests[_OWNER_MR].head = HEAD
        self._signals()
        assert current[:12] not in _doctor()
