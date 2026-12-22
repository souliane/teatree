from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.egress_transport import suppress_on_behalf_egress
from teatree.core.models import ConfigSetting
from teatree.core.on_behalf_egress import OnBehalfSlackEgress
from teatree.core.on_behalf_post_receipt import PublishedPost, notify_user_on_behalf_post
from teatree.forge_writes import audit_link, receipts
from teatree.forge_writes.limits import WriteLimits
from teatree.on_behalf_gate import OnBehalfContext
from teatree.ops.models import ForgeWrite
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import PATH, PROJECT_ID, FakeGitLab, FakeSlackLog, web_url

TOKEN = "glpat-fixture"
MR_NOTES = f"projects/{PROJECT_ID}/merge_requests/7/notes"
MR_REF = f"{PATH}!7"
SLACK_PERMALINK = "https://exampleteam.slack.com/archives/C0REVIEW/p1700000000000100"
LONG_MR_URL = "https://gitlab.com/example-group/example-product/-/merge_requests/110"


# The guard reads its setting cold: without its own store a test inherits whatever an earlier test left behind.
@pytest.mark.usefixtures("cold_config_store", "write_log_channel")
class ReceiptTests(TestCase):
    def setUp(self) -> None:
        self.gitlab = self.enterContext(FakeGitLab())
        self.enterContext(declaring([entry("proj", PATH)]))
        self.slack = FakeSlackLog()
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=self.slack))
        self.enterContext(patch("teatree.forge_writes.guard.current_session_id", return_value="session-1"))
        self.enterContext(patch("teatree.forge_writes.receipts.run_id", return_value="session-1"))
        self.notify = self.enterContext(patch("teatree.core.notify.notify_user"))
        audit_link._pending.set(())

    def receipt(self, *, destination: str, artifact_url: str) -> None:
        notify_user_on_behalf_post(
            post=PublishedPost(
                target=destination,
                action="post_comment",
                destination=destination,
                artifact_url=artifact_url,
                summary="hi",
            ),
            actor="owner",
        )

    def test_a_receipt_for_a_write_the_guard_just_logged_posts_no_second_line_and_no_dm(self) -> None:
        GitLabAPI(token=TOKEN).post_json(MR_NOTES, {"body": "hi"})

        self.receipt(destination=MR_REF, artifact_url=f"{web_url('merge_requests', 7)}#note_901")

        assert len(self.slack.lines) == 1
        self.notify.assert_not_called()

    def test_a_receipt_naming_only_the_merge_request_is_matched_too(self) -> None:
        GitLabAPI(token=TOKEN).post_json(MR_NOTES, {"body": "hi"})

        self.receipt(destination=MR_REF, artifact_url=MR_REF)

        assert len(self.slack.lines) == 1

    def test_a_slack_only_receipt_posts_one_log_line_and_no_dm(self) -> None:
        self.receipt(destination="review channel C0REVIEW", artifact_url=SLACK_PERMALINK)

        assert len(self.slack.lines) == 1
        assert "review channel C0REVIEW" in self.slack.lines[0]
        assert SLACK_PERMALINK in self.slack.lines[0]
        self.notify.assert_not_called()

    def test_a_reaction_receipt_says_it_reacted_and_names_the_channel_once(self) -> None:
        notify_user_on_behalf_post(
            post=PublishedPost(
                target="C0X",
                action="mcp_slack_react",
                destination="C0X",
                artifact_url="C0X",
                summary=":eyes:",
            ),
            actor="owner",
        )

        (line,) = self.slack.lines
        assert line.startswith("on-behalf reacted :eyes: on C0X")
        assert line.count("C0X") == 1
        assert "Posted" not in line
        assert "on-behalf post" not in line

    def test_a_reaction_receipt_made_by_the_bot_drops_the_bot_opening_too(self) -> None:
        notify_user_on_behalf_post(
            post=PublishedPost(
                target="C0X",
                action="mcp_slack_react",
                destination="C0X",
                artifact_url="C0X",
                summary=":eyes:",
            ),
            actor="bot",
        )

        (line,) = self.slack.lines
        assert line.startswith("on-behalf reacted :eyes: on C0X")
        assert line.count("C0X") == 1
        assert "Posted" not in line
        assert "factory bot" not in line

    def test_a_transition_reaction_receipt_names_the_issue_once_and_claims_no_post(self) -> None:
        issue = web_url("issues", 5)
        notify_user_on_behalf_post(
            post=PublishedPost(
                target=issue,
                action="transition_reaction:eyes",
                destination="ticket:5 review message",
                artifact_url=issue,
                summary="eyes transition reaction on ticket 5",
            ),
            actor="owner",
        )

        (line,) = self.slack.lines
        assert line.startswith("on-behalf reacted eyes transition reaction on ticket 5")
        assert line.count(issue) == 1
        assert "Posted" not in line

    def test_a_post_receipt_names_its_action_its_place_and_its_link_once_each(self) -> None:
        self.receipt(destination="review channel C0REVIEW", artifact_url=SLACK_PERMALINK)

        assert self.slack.lines == [
            f"on-behalf post_comment to review channel C0REVIEW · {SLACK_PERMALINK} · hi · run session-1"
        ]

    def test_a_post_receipt_whose_place_is_its_link_prints_it_once(self) -> None:
        self.receipt(destination=SLACK_PERMALINK, artifact_url=SLACK_PERMALINK)

        assert self.slack.lines == [f"on-behalf post_comment to {SLACK_PERMALINK} · hi · run session-1"]

    def test_a_channel_post_keeps_the_whole_merge_request_link_and_cuts_only_the_summary(self) -> None:
        asked = "please take another look at this one when you have a minute, the pipeline is green now"
        notify_user_on_behalf_post(
            post=PublishedPost(
                target=LONG_MR_URL,
                action="review_nag_post",
                destination=f"review-request thread for {LONG_MR_URL}",
                artifact_url="C0PL5OK9IJU",
                summary=asked,
            ),
            actor="owner",
        )

        assert self.slack.lines == [
            (
                f"on-behalf review_nag_post to review-request thread for {LONG_MR_URL}"
                f" · C0PL5OK9IJU · {asked[:80]} · run session-1"
            )
        ]

    def test_a_link_inside_the_summary_is_never_cut(self) -> None:
        summary = f"{'Review request ' * 4}{LONG_MR_URL}"
        assert summary.index(LONG_MR_URL) < 80 < summary.index(LONG_MR_URL) + len(LONG_MR_URL)
        notify_user_on_behalf_post(
            post=PublishedPost(
                target=LONG_MR_URL,
                action="review_request_post",
                destination="review channel C0REVIEW",
                artifact_url=SLACK_PERMALINK,
                summary=summary,
            ),
            actor="owner",
        )

        (line,) = self.slack.lines
        assert line.startswith(f"on-behalf review_request_post to review channel C0REVIEW · {SLACK_PERMALINK} · ")
        assert line.endswith(f" {LONG_MR_URL} · run session-1")

    def test_a_receipt_text_without_the_core_opening_falls_back_to_the_link_and_the_text(self) -> None:
        receipts.log_receipt(target="t", action="post", artifact_url=SLACK_PERMALINK, summary="plain text")

        assert self.slack.lines == [f"on-behalf post to {SLACK_PERMALINK} · plain text · run session-1"]

    def test_a_receipt_key_with_no_readable_action_says_post(self) -> None:
        notify_user_on_behalf_post(
            post=PublishedPost(
                target="C0X", action="Odd Action", destination="C0X", artifact_url=SLACK_PERMALINK, summary="hi"
            ),
            actor="owner",
        )

        assert self.slack.lines[0].startswith("on-behalf post to C0X · ")

    def test_a_reaction_receipt_names_the_channel_once_whatever_the_destination_says(self) -> None:
        notify_user_on_behalf_post(
            post=PublishedPost(
                target=LONG_MR_URL,
                action="merge_reaction",
                destination=f"review message for {LONG_MR_URL}",
                artifact_url="C0X",
                summary=":eyes:",
            ),
            actor="owner",
        )

        assert self.slack.lines == ["on-behalf reacted :eyes: on C0X · run session-1"]

    def test_a_slack_receipt_after_an_unrelated_gitlab_write_still_posts_its_line(self) -> None:
        GitLabAPI(token=TOKEN).post_json(MR_NOTES, {"body": "hi"})

        self.receipt(destination="review channel C0REVIEW", artifact_url=SLACK_PERMALINK)

        assert len(self.slack.lines) == 2

    def test_a_write_logged_by_another_run_does_not_suppress_the_receipt(self) -> None:
        GitLabAPI(token=TOKEN).post_json(MR_NOTES, {"body": "hi"})
        ForgeWrite.objects.update(run_id="another-run")

        self.receipt(destination=MR_REF, artifact_url=MR_REF)

        assert len(self.slack.lines) == 2

    def test_a_receipt_whose_post_slack_refuses_is_warned_and_never_raises(self) -> None:
        self.slack.ok = False

        with self.assertLogs("teatree.forge_writes.receipts", "WARNING") as logs:
            self.receipt(destination="review channel C0REVIEW", artifact_url=SLACK_PERMALINK)

        assert "receipt not posted" in logs.output[0]
        self.notify.assert_not_called()

    def test_a_receipt_naming_the_url_of_a_created_issue_is_matched_by_that_url(self) -> None:
        GitLabAPI(token=TOKEN).post_json(f"projects/{PROJECT_ID}/issues", {"title": "t"})

        self.receipt(destination=f"{PATH}#11", artifact_url=web_url("issues", 11))

        assert len(self.slack.lines) == 1

    def test_a_receipt_whose_limits_cannot_be_read_is_warned_and_never_raises(self) -> None:
        with (
            patch.object(WriteLimits, "current", side_effect=ValueError("bad")),
            self.assertLogs("teatree.forge_writes.receipts", "WARNING") as logs,
        ):
            self.receipt(destination="review channel C0REVIEW", artifact_url=SLACK_PERMALINK)

        assert "receipt failed" in logs.output[0]


REVIEW_CHANNEL = "C0PL5OK9IJU"
REACTED_TS = "1795068000.000100"
POSTED_TS = "1795068099.000200"
THREAD_TS = "1795060000.000100"


class _ColleagueSlack:
    """A colleague channel as the egress sees it; ``get_permalink`` answers like Slack's ``chat.getPermalink``."""

    def __init__(self, *, domain: str = "", posted_ts: str = POSTED_TS) -> None:
        self.domain = domain
        self.posted_ts = posted_ts
        self.asked: list[tuple[str, str]] = []

    def route_token(self, _channel: str) -> str:
        return "xoxp-user"

    def react_routed(self, **_: object) -> dict[str, object]:
        return {"ok": True}

    def post_routed(self, **_: object) -> dict[str, object]:
        return {"ok": True, "ts": self.posted_ts}

    def get_permalink(self, *, channel: str, ts: str) -> str:
        self.asked.append((channel, ts))
        return f"https://{self.domain}/archives/{channel}/p{ts.replace('.', '')}" if self.domain else ""


@pytest.mark.usefixtures("cold_config_store", "write_log_channel")
class AuditLineLinksTheSlackMessageTests(TestCase):
    def setUp(self) -> None:
        self.slack = FakeSlackLog()
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=self.slack))
        self.enterContext(patch("teatree.forge_writes.receipts.run_id", return_value="session-1"))
        self.enterContext(patch("teatree.core.notify.notify_user"))
        self.enterContext(patch("teatree.core.on_behalf_gate_recorded.action_held", return_value=False))
        self.enterContext(patch("teatree.core.on_behalf_gate_recorded.owner_voice_forbidden", return_value=False))
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{REVIEW_CHANNEL}"])

    def test_a_reaction_line_links_the_reacted_message_by_its_channel_and_ts(self) -> None:
        OnBehalfSlackEgress(_ColleagueSlack(domain="example.slack.com")).react(
            channel=REVIEW_CHANNEL,
            ts=REACTED_TS,
            emoji="merge",
            target=REVIEW_CHANNEL,
            action="merge_reaction",
            summary=":merge: broadcast outcome",
        )

        (line,) = self.slack.lines
        permalink = f"https://example.slack.com/archives/{REVIEW_CHANNEL}/p1795068000000100"
        assert line == (
            f"on-behalf reacted :merge: broadcast outcome on {REVIEW_CHANNEL} · <{permalink}|message> · run session-1"
        )

    def test_a_reaction_on_a_merge_request_message_keeps_the_merge_request_and_links_the_message(self) -> None:
        OnBehalfSlackEgress(_ColleagueSlack(domain="example.slack.com")).react(
            channel=REVIEW_CHANNEL,
            ts=REACTED_TS,
            emoji="merge",
            target=LONG_MR_URL,
            action="merge_reaction",
            artifact_url=LONG_MR_URL,
            summary=":merge: on merged review-request",
        )

        (line,) = self.slack.lines
        assert (
            f" on {LONG_MR_URL} · <https://example.slack.com/archives/{REVIEW_CHANNEL}/p1795068000000100|message> · "
            in line
        )

    def test_a_thread_reply_links_the_reply_with_its_thread_ts(self) -> None:
        OnBehalfSlackEgress(_ColleagueSlack()).post(
            channel=REVIEW_CHANNEL,
            text="ready again",
            target=LONG_MR_URL,
            action="review_nag_post",
            thread_ts=THREAD_TS,
            destination=f"review-request thread for {LONG_MR_URL}",
            summary="re-ping #2",
            context=OnBehalfContext(own_mr=True, target=LONG_MR_URL),
        )

        (line,) = self.slack.lines
        reply = (
            f"https://slack.com/archives/{REVIEW_CHANNEL}/p1795068099000200?thread_ts={THREAD_TS}&cid={REVIEW_CHANNEL}"
        )
        assert line == (
            f"on-behalf review_nag_post to review-request thread for {LONG_MR_URL} · {REVIEW_CHANNEL} · re-ping #2"
            f" · <{reply}|message> · run session-1"
        )

    def test_a_post_slack_gave_no_ts_for_says_so_in_words(self) -> None:
        OnBehalfSlackEgress(_ColleagueSlack(posted_ts="")).post(
            channel=REVIEW_CHANNEL,
            text="ready again",
            target=LONG_MR_URL,
            action="review_nag_post",
            destination=f"review-request thread for {LONG_MR_URL}",
            summary="re-ping #2",
            context=OnBehalfContext(own_mr=True, target=LONG_MR_URL),
        )

        (line,) = self.slack.lines
        assert f" · message in {REVIEW_CHANNEL}: no link, Slack gave no timestamp · run session-1" in line

    def test_a_previewed_reaction_never_asks_slack_for_the_permalink(self) -> None:
        slack = _ColleagueSlack(domain="example.slack.com")

        with suppress_on_behalf_egress(lambda *_: {"ok": True}):
            OnBehalfSlackEgress(slack).react(
                channel=REVIEW_CHANNEL, ts=REACTED_TS, emoji="merge", target=REVIEW_CHANNEL, action="merge_reaction"
            )

        assert slack.asked == []
        assert f"<https://slack.com/archives/{REVIEW_CHANNEL}/p1795068000000100|message>" in self.slack.lines[0]
