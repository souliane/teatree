import json
import os
import tempfile
from io import StringIO
from typing import NamedTuple
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.backend_protocols import DraftState
from teatree.core.gates.review_request_guard import GuardDecision
from teatree.core.models import ConfigSetting, DeferredQuestion, OnBehalfApproval, ReviewRequestPost
from teatree.core.pr_message import PrMessage
from tests._followup_forge_kit import OPS_REVIEW_CHANNEL, REVIEW_CHANNEL, SERVICE_REVIEW_CHANNEL
from tests.factories import clean_review_at

pytestmark = [pytest.mark.usefixtures("factory_scene"), pytest.mark.real_review_routes]

_CREW = REVIEW_CHANNEL.channel_id
_OPS = OPS_REVIEW_CHANNEL.channel_id
_OWN_CHANNEL = SERVICE_REVIEW_CHANNEL.channel_id
_COMMAND = "teatree.core.management.commands.review_request_post"
_HEAD = "4" * 40


def _mr(project: str, number: int = 41) -> str:
    return f"https://gitlab.com/example-group/{project}/-/merge_requests/{number}"


class _Forge:
    def __init__(self, mr_url: str) -> None:
        self._mr_url = mr_url

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        return DraftState.NOT_DRAFT

    def current_user(self) -> str:
        return "the-owner"

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[dict[str, object]]:
        _ = (author, updated_after)
        return [
            {
                "web_url": self._mr_url,
                "title": "fix(scope): thing",
                "sha": _HEAD,
                "head_pipeline": {"sha": _HEAD, "status": "success"},
            }
        ]

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        _ = (repo, pr_iid)
        return []

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = (slug, pr_id)
        return _HEAD

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage:
        _ = (slug, pr_id)
        return PrMessage(
            title="fix(scope): thing", body="fix(scope): thing\n\n## What\nThe thing.\n\n## Why\nIt broke."
        )


class _RecordingSlack:
    def __init__(self) -> None:
        self.posts: list[dict[str, str]] = []

    def resolve_channel_token(self, channel_id: str) -> str:
        _ = channel_id
        return "xoxb-recording"

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> dict[str, object]:
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return {"ok": True, "ts": "1.23"}

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> dict[str, object]:
        _ = as_bot
        return self.post_message(channel=channel, text=text, thread_ts=thread_ts)

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://team.slack.com/archives/{channel}/p{ts.replace('.', '')}"


class _Outcome(NamedTuple):
    exit_code: int
    payload: dict[str, object]


class TestAReviewRequestGoesToItsRepositorysChannel(TestCase):
    def setUp(self) -> None:
        self.slack = _RecordingSlack()
        self.enterContext(patch.dict(os.environ, {"T3_DATA_DIR": tempfile.mkdtemp()}))
        ConfigSetting.objects.set_value(
            "send_proxy_allowlist", [f"slack:{_CREW}", f"slack:{_OPS}", f"slack:{_OWN_CHANNEL}"]
        )

    def _post(self, mr_url: str) -> _Outcome:
        forge = _Forge(mr_url)
        OnBehalfApproval.record(target=mr_url, action="review_request_post", approver_id="the-owner")
        clean_review_at(mr_url, _HEAD)
        output = StringIO()
        exit_code = 0
        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=forge),
            patch(f"{_COMMAND}._owner_authorship", return_value=True),
            patch(f"{_COMMAND}.messaging_from_overlay", return_value=self.slack),
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.slack),
            patch(f"{_COMMAND}.should_post_review_request", return_value=GuardDecision(action="post")),
        ):
            try:
                call_command(
                    "review_request_post",
                    *("--mr-url", mr_url, "--approver", "the-owner", "--head-sha", _HEAD),
                    stdout=output,
                )
            except SystemExit as stopped:
                exit_code = int(stopped.code or 0)
        return _Outcome(exit_code, json.loads(output.getvalue().strip().splitlines()[-1]))

    def test_an_engineering_repository_posts_in_the_engineering_review_channel(self) -> None:
        outcome = self._post(_mr("example-product"))

        assert outcome.payload["action"] == "post"
        assert [post["channel"] for post in self.slack.posts] == [_CREW]

    def test_an_ops_repository_posts_in_the_ops_reviews_channel(self) -> None:
        outcome = self._post(_mr("infra"))

        assert outcome.payload["action"] == "post"
        assert [post["channel"] for post in self.slack.posts] == [_OPS]

    def test_a_repository_with_its_own_channel_posts_there(self) -> None:
        outcome = self._post(_mr("svc-tools"))

        assert outcome.payload["action"] == "post"
        assert [post["channel"] for post in self.slack.posts] == [_OWN_CHANNEL]

    def test_the_factorys_own_repositories_are_refused_and_nothing_is_claimed(self) -> None:
        for project in ("tooling/example-factory", "tooling/billingapi"):
            with self.subTest(project=project):
                outcome = self._post(_mr(project))

                assert (outcome.exit_code, outcome.payload["reason"]) == (2, "factory_reviewed_repo")
        assert self.slack.posts == []
        assert ReviewRequestPost.objects.count() == 0

    def test_a_repository_with_no_row_posts_nowhere_and_asks_the_owner_once_per_merge_request(self) -> None:
        mr_url = _mr("some-unlisted-repo")

        with patch("teatree.core.notify.notify_user", return_value=True) as dm:
            first = self._post(mr_url)
            second = self._post(mr_url)

        assert [(run.exit_code, run.payload["action"], run.payload["reason"]) for run in (first, second)] == [
            (0, "draft", "no_review_channel_for_repo")
        ] * 2
        assert self.slack.posts == []
        assert {call.kwargs["idempotency_key"] for call in dm.call_args_list} == {
            f"review_request_unrouted:{mr_url.lower()}"
        }
        assert "example-group/some-unlisted-repo" in dm.call_args_list[0].args[0]
        assert DeferredQuestion.objects.count() == 0
