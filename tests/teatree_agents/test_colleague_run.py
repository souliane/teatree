"""A colleague tags the bot: the cycle takes it, the reply goes out as the bot, a work request is one admin card."""

from typing import Self
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import DeferredQuestion, PendingChatInjection, Session, Task, Ticket
from teatree.loop.scanners.slack_dm_recorder import SlackDmRecorder
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.types import AskerLevel, RawAPIDict
from tests._owner_channel import OWNER_SLACK_ID, register_slack_person
from tests.teatree_agents.test_owner_answer import ADMIN_USER_TOKEN, BOT_TOKEN, _SlackTransport

BOT_SLACK_ID = "U0FACTORYBOT"
COLLEAGUE = "U0COLLEAGUE"
CHANNEL = "C0TEAM"


PERMALINK = "https://example.slack.com/archives/C0TEAM/p1794996000000100"


class _Slack:
    def __init__(self, *, permalink: str = "") -> None:
        self.backend = SlackBotBackend(bot_token=BOT_TOKEN, user_token=ADMIN_USER_TOKEN, user_id=OWNER_SLACK_ID)
        self.transport = _SlackTransport(
            posted={"ok": True, "ts": "1794996099.000100"}, bot_user_id=BOT_SLACK_ID, permalink=permalink
        )

    def __enter__(self) -> Self:
        self._patches = (
            patch.object(self.backend, "_http", self.transport),
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend),
        )
        for active in self._patches:
            active.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        for active in self._patches:
            active.stop()

    def posted_messages(self) -> list[tuple[str, RawAPIDict]]:
        return [(token, payload) for method, token, payload in self.transport.posts if method == "chat.postMessage"]


def _mention(text: str) -> RawAPIDict:
    return {"type": "app_mention", "user": COLLEAGUE, "channel": CHANNEL, "ts": "1794996000.000100", "text": text}


class TestAColleaguesChannelMentionReachesTheCoordinator(TestCase):
    def setUp(self) -> None:
        register_slack_person(COLLEAGUE, superuser=False)

    def test_the_mention_becomes_a_coordinating_turn_marked_as_a_colleagues(self) -> None:
        with _Slack() as slack:
            recorded = SlackDmRecorder(backend=slack.backend).record_events(
                [_mention(f"<@{BOT_SLACK_ID}> is my merge request green?")]
            )
            run_slack_answer_cycle(messaging_resolver=lambda _overlay: slack.backend)

        task = Task.objects.get(phase="coordinating")
        assert recorded == 1
        assert task.slack_answer_context().get("asker_level") == AskerLevel.COLLEAGUE

    def test_a_message_that_names_only_the_admin_is_not_taken(self) -> None:
        with _Slack() as slack:
            recorded = SlackDmRecorder(backend=slack.backend).record_events(
                [_mention(f"<@{OWNER_SLACK_ID}> can you look at this?")]
            )

        assert recorded == 0
        assert not PendingChatInjection.objects.exists()


_EXPORT_REQUEST = {"kind": "request_work", "text": "Export the priority board to a spreadsheet."}


def _colleague_turn() -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree")
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, overlay="t3-teatree", agent_id="coordinating"),
        phase="coordinating",
        slack_origin={"channel": CHANNEL, "slack_ts": "1794996000.000100", "asker_level": AskerLevel.COLLEAGUE},
    )
    task.claim(claimed_by="loop-slot")
    return task


class TestAColleaguesRunEndsWithOneAdminCardAndABotReply(TestCase):
    def test_a_work_request_is_one_card_and_the_reply_names_it_under_the_bot_token(self) -> None:
        task = _colleague_turn()
        result = {
            "summary": "answered a colleague",
            "answer": {"text": "That export is not built yet.", "thread_ref": "1794996000.000100"},
            "actions": [_EXPORT_REQUEST],
        }

        with _Slack() as slack, self.captureOnCommitCallbacks(execute=True):
            attempt = record_result_envelope(task, result)

        assert attempt.error == ""
        assert DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION).count() == 1
        [(token, payload)] = slack.posted_messages()
        assert token == BOT_TOKEN
        assert "I passed your request to the admins" in str(payload["text"])
        assert not Task.objects.exclude(pk=task.pk).exists()


class TestTheCardLinksTheColleaguesMessage(TestCase):
    def _card_subject(self, slack: _Slack) -> dict[str, object]:
        result = {"summary": "s", "answer": {"text": "Passed on."}, "actions": [_EXPORT_REQUEST]}
        with slack, self.captureOnCommitCallbacks(execute=True):
            attempt = record_result_envelope(_colleague_turn(), result)
        assert attempt.error == ""
        evidence = DeferredQuestion.objects.get().evidence
        assert isinstance(evidence, dict)
        return evidence["about"]

    def test_the_card_subject_links_the_message(self) -> None:
        assert self._card_subject(_Slack(permalink=PERMALINK))["url"] == PERMALINK

    def test_a_link_slack_cannot_give_still_raises_the_card(self) -> None:
        slack = _Slack()
        with patch.object(slack.transport, "get", side_effect=ConnectionError("slack is down")):
            subject = self._card_subject(slack)

        assert "url" not in subject
