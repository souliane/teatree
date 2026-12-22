import os
import re
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import pytest
from django.test import TestCase

from teatree.backends.messaging_noop import NoopMessagingBackend
from teatree.core import authoring_credential
from teatree.core.backend_factory import OverlayBackends
from teatree.core.models import (
    LoopState,
    Mode,
    ModeOverride,
    ScanCursor,
    ScannedBroadcast,
    ScannerFault,
    Session,
    Task,
    Ticket,
)
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke import colleague_review_probe, smoke_rubric
from teatree.smoke.connector_probes import WORKER_CHECKS
from teatree.smoke.smoke_rubric import FAILED, NOT_TESTABLE, WORKED, ProbeResult
from teatree.smoke.smoke_ticket import Places, run_id, smoke_ticket
from teatree.smoke.worker_probes import RunContext
from teatree.types import ChannelReadRefusedError, RawAPIDict
from tests._broadcast_scan_kit import (
    GITLAB_API,
    HEAD_SHA,
    GitlabForge,
    answer,
    api_url,
    enter_present_posture,
    mr_url,
    refusal,
)

pytestmark = pytest.mark.usefixtures("factory_scene")

_ROOT = Path(__file__).parents[2]
_IID = 12
_URL = mr_url("example-product", _IID)
_DAY = 24 * 3600
_PROJECT = f"{GITLAB_API}/example-group%2Fexample-product"
_PROJECT_INFO = {
    "id": 7,
    "visibility": "private",
    "path": "example-product",
    "path_with_namespace": "example-group/example-product",
    "default_branch": "main",
}


class _Forge(GitlabForge):
    def __call__(self, url: str, **kwargs: Any) -> httpx.Response:
        if urlsplit(url).path.endswith("/discussions"):
            return httpx.Response(200, json=[], request=httpx.Request("GET", url))
        return super().__call__(url, **kwargs)


@dataclass
class _Slack(NoopMessagingBackend):
    history: list[RawAPIDict] = field(default_factory=list)
    refused: str = ""
    sent: list[str] = field(default_factory=list)

    def fetch_channel_history(self, *, channel: str, limit: int = 50) -> list[RawAPIDict]:
        del channel
        return [] if self.refused else list(self.history[:limit])

    def fetch_channel_history_or_refuse(self, *, channel: str, limit: int = 50) -> list[RawAPIDict]:
        if self.refused:
            raise ChannelReadRefusedError(channel, self.refused)
        return self.fetch_channel_history(channel=channel, limit=limit)

    def react_routed(self, **_: Any) -> RawAPIDict:
        self.sent.append("react_routed")
        return {"ok": True}

    def react(self, **_: Any) -> RawAPIDict:
        self.sent.append("react")
        return {"ok": True}

    @staticmethod
    def auth_test() -> RawAPIDict:
        return {"ok": True, "user_id": "U_BOT"}


def _broadcast(url: str, *, age_seconds: float = 60.0) -> RawAPIDict:
    return {"ts": f"{time.time() - age_seconds:.6f}", "text": f"please review {url}"}


class _ProbesTheReviewPath(TestCase):
    def setUp(self) -> None:
        self.forge = _Forge(
            {
                _PROJECT: (200, _PROJECT_INFO, {}),
                **{api_url("example-product", iid): answer(author="a-colleague") for iid in (_IID, 13, 14)},
                **{f"{GITLAB_API}/7/merge_requests/{iid}": answer(author="a-colleague") for iid in (_IID, 13, 14)},
            }
        )
        enter_present_posture(self, self.forge)
        self.enterContext(patch.dict(os.environ, {"FACTORY_WRITE_GUARD": "raise"}))
        self.enterContext(patch.object(authoring_credential, "gitlab_token_for_remote", return_value="test-token"))
        Mode.objects.filter(name="present").update(entries={"review": True})
        self.slack = _Slack(history=[_broadcast(_URL)])
        backends = [OverlayBackends(name=FACTORY_OVERLAY, messaging=self.slack, overlay=get_overlay(FACTORY_OVERLAY))]
        self.enterContext(patch.object(colleague_review_probe, "iter_overlay_backends", return_value=backends))
        ticket = Ticket.objects.create(
            overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, issue_url="https://gitlab.com/acme/app/-/work_items/1"
        )
        self.context = RunContext(ticket, {})

    def _check(self) -> ProbeResult:
        return WORKER_CHECKS["colleague-review-path"](self.context)


class TestAHealthyReviewChannelReachesAReviewerTask(_ProbesTheReviewPath):
    def test_a_colleague_broadcast_mints_its_reviewer_task_and_leaves_nothing_behind(self) -> None:
        answer_ = self._check()

        assert answer_.result == WORKED, answer_
        assert f"a new broadcast of {_URL} is dispatched to a reviewer" in answer_.evidence
        assert list(ScannedBroadcast.objects.values_list("slack_ts", flat=True)) == [self.slack.history[0]["ts"]]
        assert not Task.objects.exists()
        assert self.slack.sent == []

    def test_a_channel_with_no_open_colleague_merge_request_is_not_testable_yet(self) -> None:
        self.slack.history = []

        answer_ = self._check()

        assert answer_.result == NOT_TESTABLE, answer_
        assert "no open colleague merge request" in answer_.evidence


class TestTheScanMustEndInsideItsBudget(_ProbesTheReviewPath):
    def test_an_open_timeout_of_the_loops_last_scan_fails_naming_the_budget(self) -> None:
        ScannerFault.objects.record_failure(f"slack_broadcasts[{FACTORY_OVERLAY}]", "TimeoutError", "timed out")

        answer_ = self._check()

        assert answer_.result == FAILED
        assert "TimeoutError" in answer_.evidence
        assert "60 s budget" in answer_.fix

    def test_a_cut_pass_that_moves_the_stored_cursor_passes_naming_what_the_next_pass_reads(self) -> None:
        self.slack.history = [_broadcast(mr_url("example-product", iid)) for iid in (_IID, 13, 14)]
        with patch.object(SlackBroadcastsScanner, "scan_deadline_seconds", 10.0, create=True):
            answer_ = self._check()

        assert answer_.result == WORKED, answer_.evidence
        assert "3 messages fetched and 1 handled" in answer_.evidence
        assert "2 broadcasts left for the next pass, which resumes after the last one read" in answer_.evidence

    def test_a_cut_pass_whose_stored_cursor_does_not_move_fails(self) -> None:
        self.slack.history = [_broadcast(mr_url("example-product", iid)) for iid in (_IID, 13, 14)]
        with patch.object(SlackBroadcastsScanner, "scan_deadline_seconds", 10.0, create=True):
            self._check()
            with patch.object(ScanCursor.objects, "read"):
                answer_ = self._check()

        assert answer_.result == FAILED, answer_.evidence
        assert "the stored cursor did not move since the last pass" in answer_.evidence
        assert "stores no new cursor" in answer_.fix

    def test_a_cut_pass_that_stored_no_cursor_fails(self) -> None:
        self.slack.history = [_broadcast(mr_url("example-product", iid)) for iid in (_IID, 13, 14)]
        with (
            patch.object(SlackBroadcastsScanner, "scan_deadline_seconds", 10.0, create=True),
            patch.object(ScanCursor.objects, "read"),
        ):
            answer_ = self._check()

        assert answer_.result == FAILED, answer_.evidence
        assert "2 broadcasts left for the next pass" in answer_.evidence
        assert "the stored cursor did not move since the last pass" in answer_.evidence

    def test_a_pass_that_finishes_after_a_cut_one_resumes_where_it_stopped_and_passes(self) -> None:
        self.slack.history = [_broadcast(mr_url("example-product", iid)) for iid in (_IID, 13, 14)]
        with patch.object(SlackBroadcastsScanner, "scan_deadline_seconds", 10.0, create=True):
            self._check()
        assert ScanCursor.objects.count() == 1

        answer_ = self._check()

        assert answer_.result == WORKED, answer_.evidence
        assert "3 messages fetched and 3 handled" in answer_.evidence
        assert not ScanCursor.objects.exists()

    def test_a_broadcast_a_cut_pass_never_reached_still_counts_as_waiting(self) -> None:
        old = 5 * 3600.0
        self.slack.history = [
            _broadcast(mr_url("example-product", _IID)),
            *(_broadcast(mr_url("example-product", iid), age_seconds=old) for iid in (13, 14)),
        ]
        with patch.object(SlackBroadcastsScanner, "scan_deadline_seconds", 10.0, create=True):
            answer_ = self._check()

        assert answer_.result == FAILED
        assert mr_url("example-product", 13) in answer_.evidence.split("stalled:")[1]


class TestColleagueReviewsMustBeAllowedAndReadable(_ProbesTheReviewPath):
    def test_a_held_review_loop_fails_with_the_reason_the_loop_table_gives(self) -> None:
        LoopState.objects.pause("review")

        answer_ = self._check()

        assert answer_.result == FAILED
        assert "t3 loop resume review" in answer_.fix
        assert not Task.objects.exists()

    def test_a_preset_that_holds_colleague_reviews_fails_naming_the_preset(self) -> None:
        Mode.objects.update_or_create(name="away", defaults={"entries": {"review": True}, "allowed_actions": []})
        ModeOverride.objects.set_override("away", reason="the posture this test exercises")

        answer_ = self._check()

        assert answer_.result == FAILED
        assert "the preset away holds colleague reviews" in answer_.evidence
        assert "colleague_pr_review" in answer_.fix

    def test_a_review_channel_the_bot_cannot_read_fails(self) -> None:
        self.slack.refused = "not_in_channel"

        answer_ = self._check()

        assert answer_.result == FAILED
        assert "cannot read the review channel (not_in_channel)" in answer_.evidence
        assert "Invite the factory bot" in answer_.fix

    def test_a_repository_the_forge_will_not_show_fails_naming_it(self) -> None:
        self.forge.answers[api_url("example-product", _IID)] = refusal(404)

        answer_ = self._check()

        assert answer_.result == FAILED
        assert "example-group/example-product" in answer_.evidence
        assert "example-group/example-product" in answer_.fix


class TestABroadcastThatWaitedTooLongFailsTheRow(_ProbesTheReviewPath):
    def test_a_colleague_merge_request_waiting_a_day_with_no_reviewer_task_is_named(self) -> None:
        self.slack.history = [_broadcast(_URL, age_seconds=_DAY)]

        answer_ = self._check()

        assert answer_.result == FAILED
        assert f"{_URL} (24 h)" in answer_.evidence
        assert _URL in answer_.fix

    def test_a_merge_request_whose_review_task_is_open_is_not_named(self) -> None:
        self.slack.history = [_broadcast(_URL, age_seconds=_DAY)]
        reviewer = Ticket.objects.create(issue_url=_URL, overlay=FACTORY_OVERLAY, role=Ticket.Role.REVIEWER)
        session = Session.objects.create(ticket=reviewer, agent_id="external-review")
        Task.objects.create(ticket=reviewer, session=session, phase="reviewing")

        answer_ = self._check()

        assert answer_.result == WORKED, answer_

    def test_a_delivered_review_covers_a_broadcast_a_cut_pass_never_reached(self) -> None:
        old = 5 * 3600.0
        self.slack.history = [
            _broadcast(mr_url("example-product", _IID)),
            *(_broadcast(mr_url("example-product", iid), age_seconds=old) for iid in (13, 14)),
        ]
        delivered = Ticket.objects.create(
            issue_url=mr_url("example-product", 13), overlay=FACTORY_OVERLAY, role=Ticket.Role.REVIEWER
        )
        Ticket.objects.filter(pk=delivered.pk).update(state=Ticket.State.REVIEW_DELIVERED)
        with patch.object(SlackBroadcastsScanner, "scan_deadline_seconds", 10.0, create=True):
            answer_ = self._check()

        stalled = answer_.evidence.split("stalled:")[1]
        assert answer_.result == FAILED
        assert mr_url("example-product", 13) not in stalled
        assert mr_url("example-product", 14) in stalled

    def test_a_merge_request_already_reviewed_at_its_head_is_not_named(self) -> None:
        self.slack.history = [_broadcast(_URL, age_seconds=_DAY)]
        Ticket.objects.create(
            issue_url=_URL, overlay=FACTORY_OVERLAY, role=Ticket.Role.REVIEWER, extra={"discharged_sha": HEAD_SHA}
        )

        answer_ = self._check()

        assert "stalled: no broadcast waits without a reviewer task" in answer_.evidence, answer_


def test_the_row_the_run_writes_links_to_the_module_that_defines_the_check() -> None:
    places = Places("logs", "admin", "message", "page", "sandbox", "project")
    line = next(
        line
        for line in smoke_ticket(run_id("box-a", date(2026, 11, 20)), "box-a", places).description.splitlines()
        if "[colleague-review-path]" in line
    )
    linked = re.findall(r"\]\(([^)]+)\)", line)

    assert linked
    assert {(_ROOT / smoke_rubric.PATH).parent.joinpath(path).resolve() for path in linked} == {
        Path(colleague_review_probe.__file__).resolve()
    }
