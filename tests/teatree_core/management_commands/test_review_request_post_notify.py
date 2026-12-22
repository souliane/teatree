"""``review_request_post`` fires the after-receipt visibility DM.

A successful post to the review channel must be followed by exactly one
bot→user DM (``on_behalf_post:`` BotPing); a refused post (no
approval) must NOT emit one — the post never happened. Mirrors
``test_review_request_post_command``'s ``_FakeBackend`` harness for the
messaging boundary; the ``notify_user`` orchestration + BotPing ledger
run for real.
"""

import contextlib
import io
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.review_request_guard import GuardDecision, GuardTarget
from teatree.core.models import BotPing, OnBehalfApproval
from tests._control_store import ControlStore
from tests._send_gate import allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import posture_forbids_cm
from tests.teatree_core.conftest import ready_review_batch_for_test, record_review_request_prerequisites_for_test

_MR_URL = "https://gitlab.com/org/repo/-/merge_requests/385"
_TARGET = GuardTarget(channel_id="C_REVIEW", channel_name="review-channel", token="xoxp")
_CMD = "teatree.core.management.commands.review_request_post"


class _FakeBackend:
    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> dict[str, object]:
        return {"ok": True, "ts": "1.23"}

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> dict[str, object]:
        self.as_bot = as_bot
        return self.post_message(channel=channel, text=text, thread_ts=thread_ts)

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://team.slack.com/archives/{channel}/p{ts.replace('.', '')}"


def _notify_backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D-OPERATOR"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.0001"}
    backend.get_permalink.return_value = "https://slack.example/archives/D-OPERATOR/p1"
    return backend


class _Base(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        # ``slack_user_id`` resolves via the Django-free cold reader from the overlay registry.
        control_store.set_setting("overlays", {"acme": {"slack_user_id": "U-OPERATOR"}})
        self.monkeypatch = monkeypatch

    def setUp(self) -> None:
        super().setUp()
        allow_slack_channels(_TARGET.channel_id)
        self._tmp = Path(tempfile.mkdtemp())
        self._prev_data_dir = os.environ.get("T3_DATA_DIR")
        os.environ["T3_DATA_DIR"] = str(self._tmp)

    def tearDown(self) -> None:
        if self._prev_data_dir is None:
            os.environ.pop("T3_DATA_DIR", None)
        else:
            os.environ["T3_DATA_DIR"] = self._prev_data_dir
        shutil.rmtree(self._tmp, ignore_errors=True)
        super().tearDown()

    def _run(self, *extra: str) -> int:
        buf = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(buf):
            try:
                call_command("review_request_post", "--mr-url", _MR_URL, "--approver", "souliane", *extra)
            except SystemExit as exc:
                code = int(exc.code) if isinstance(exc.code, int) else 1
        return code


class TestReviewRequestPostAfterReceipt(_Base):
    @pytest.fixture(autouse=True)
    def _gate_on(self) -> Iterator[None]:
        # The shipped autonomy collapses an unset mode to IMMEDIATE; this
        # case is about the gate BLOCKING, so it pins the mode it exercises.
        with posture_forbids_cm():
            yield

    def test_successful_post_emits_after_receipt_dm(self) -> None:
        OnBehalfApproval.record(target=_MR_URL, action="review_request_post", approver_id="souliane")
        head_sha = "a" * 40
        ticket = record_review_request_prerequisites_for_test(head_sha, mr_url=_MR_URL)
        notify_backend = _notify_backend()
        self.monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda: notify_backend)

        with (
            ready_review_batch_for_test(_MR_URL),
            # The draft gate precedes the post and fails CLOSED against the
            # unreachable forge of a test env; it has its own suite.
            patch(f"{_CMD}.draft_refusal_reason", return_value=""),
            patch(f"{_CMD}._owner_authorship", return_value=True),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=_FakeBackend()),
        ):
            code = self._run("--ticket-id", str(ticket.pk), "--head-sha", head_sha)

        assert code == 0
        ping = BotPing.objects.get(idempotency_key__startswith=f"on_behalf_post:{_MR_URL}:review_request_post")
        assert ping.status == BotPing.Status.SENT
        assert ping.kind == BotPing.Kind.INFO

    def test_refused_post_emits_no_after_receipt_dm(self) -> None:
        notify_backend = _notify_backend()
        self.monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda: notify_backend)

        # No OnBehalfApproval recorded → the pre-gate refuses; the
        # post never happens so the after-receipt DM must NOT fire.
        with (
            patch(f"{_CMD}._owner_authorship", return_value=True),
            patch(f"{_CMD}.resolve_guard_target", return_value=_TARGET),
            patch(f"{_CMD}.should_post_review_request", return_value=GuardDecision(action="post")),
            patch(f"{_CMD}.messaging_from_overlay", return_value=_FakeBackend()),
        ):
            code = self._run()

        assert code == 2
        assert not BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:").exists()
