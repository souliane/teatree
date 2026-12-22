"""Owner-question Slack roundtrip: record → admin-channel card → thread reply → answer applied once.

The full bridge end to end with only the network mocked:

- an owner decision is recorded with ``questions record --decision`` and the
first-post drain delivers it through the one ``notify_user`` egress to the admin
card channel (a loop-driven ``AskUserQuestion`` is internal and never reaches Slack);
- the admin's reply in the card's thread enters through the live receiver's door,
``record_slack_dm``, as a ``PendingChatInjection`` row;
- the real Slack-answer cycle binds the reply to the card and applies it once;
the answer is then readable on demand.
"""

import io
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from django.core.management import call_command

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import PendingChatInjection
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.loop.inbound_reading import InboundReading, read_inbound
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.loops import slack_inbound
from tests._owner_channel import ADMIN_CHANNEL
from tests.integration.slack_bridge_e2e.conftest import FakeSlackTransport, _own_loop

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = [pytest.mark.django_db, pytest.mark.integration]

_OPTIONS = json.dumps(
    [
        {"label": "staging", "description": "I deploy to the test environment first.", "recommended": True},
        {"label": "prod", "description": "I deploy to the live environment."},
    ]
)


def _reader_without_a_model(text: str) -> InboundReading:
    return read_inbound(text, one_shot=lambda *_args, **_kwargs: None)


def _thread_reply(card_ts: str, text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "channel_type": "channel",
        "channel": ADMIN_CHANNEL,
        "ts": f"{time.time():.6f}",
        "thread_ts": card_ts,
        "parent_user_id": "B_BOT",
        "user": "U_HUMAN",
        "text": text,
    }


@pytest.fixture
def fresh_recorders() -> Iterator[None]:
    slack_inbound.reset_dm_recorders()
    yield
    slack_inbound.reset_dm_recorders()


class TestAskUserQuestionRoundtrip:
    @pytest.mark.usefixtures("fresh_recorders")
    def test_record_then_reply_then_apply(
        self,
        transport: FakeSlackTransport,
        overlay_backend: SlackBotBackend,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _own_loop("s-loop", monkeypatch, tmp_path)

        call_command(
            "questions",
            "record",
            "Which env?",
            "--decision",
            "architecture",
            "--checked",
            "The ticket names no target environment.",
            "--why",
            "The deploy needs a target before it can start.",
            "--blocker",
            "Only the owner picks the environment.",
            "--options",
            _OPTIONS,
            "--subject-title",
            "The deploy environment",
            "--dedupe-marker",
            "planning:7:environment",
        )
        drain_unmirrored_deferred_questions(user_id="U_HUMAN", backend=overlay_backend)
        question = DeferredQuestion.objects.get()
        assert question.slack_ts != "", "the first-post drain did not deliver the question"
        assert question.slack_channel == ADMIN_CHANNEL

        reply = _thread_reply(question.slack_ts, "staging")
        assert slack_inbound.record_slack_dm("", reply)
        assert not slack_inbound.record_slack_dm("", reply)

        def cycle() -> int:
            return run_slack_answer_cycle(
                messaging_resolver=lambda _overlay: overlay_backend, reader=_reader_without_a_model
            ).answered_question

        assert (cycle(), cycle()) == (1, 0)

        question.refresh_from_db()
        assert question.answer_text == "staging"
        assert question.resolved_via == "slack"
        assert PendingChatInjection.objects.count() == 1

        listed = io.StringIO()
        call_command("questions", "list", "--all", "--json", stdout=listed)
        assert {"id": question.pk, "answer": "staging"}.items() <= json.loads(listed.getvalue())[0].items()
