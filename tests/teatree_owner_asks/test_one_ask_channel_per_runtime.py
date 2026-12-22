# test-path: cross-cutting — one ask channel across the loop, the Slack backend and the owner-asks reading.
import io
import json
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command

from teatree.agents import one_shot
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.http import SlackHttpClient
from teatree.core.modelkit.question_card import REPLY_LINE_WITHOUT_OPTIONS
from teatree.core.models import BotPing, DeferredQuestion, PendingChatInjection, Session, Task, Ticket
from teatree.core.models.task_handoff import RESUME_ANSWER_PREFIX
from teatree.loop.inbound_reading import InboundReading, read_inbound
from teatree.loop.scanners.askuserquestion_reply import AskUserQuestionReplyScanner
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.loops import slack_inbound
from tests._admin_channel_kit import ADMIN_CHANNEL
from tests._session_opt_in_kit import opt_in

pytestmark = pytest.mark.django_db

REPO_ROOT = Path(__file__).resolve().parents[2]
OWNER = "U_HUMAN"
BOT = "xoxb-bot"
OWNER_DM = "D-USER"
CARD_TS = "1700000000.000100"
REPLY_TS = "1700000000.0050"
MIRROR_KEY_PREFIX = "mirror-deferred-question:"
RETIRED_MAILBOX_DIRNAME = "answer-handback"

# conftest refuses these two for every overlay test; the fake Slack puts the real ones back under a fake wire.
_REAL_POST_RESPONSE = SlackHttpClient._post_response
_REAL_GET = SlackHttpClient.get


def _ask_in(transcript: Path) -> dict[str, Any]:
    return {
        "tool_name": "AskUserQuestion",
        "tool_input": {"questions": [{"question": "Which env?", "options": [{"label": "staging"}, {"label": "prod"}]}]},
        "session_id": "s-loop",
        "transcript_path": str(transcript),
    }


def _minutes_ago(minutes: float) -> str:
    return (datetime.now(tz=UTC) - timedelta(minutes=minutes)).isoformat()


def _owner_prompt(minutes: float) -> dict[str, Any]:
    return {
        "type": "user",
        "origin": {"kind": "human"},
        "timestamp": _minutes_ago(minutes),
        "message": {"role": "user", "content": "Look into the failing deploy, then ask me which env to use."},
    }


def _scheduled_fire(minutes: float) -> dict[str, Any]:
    return {
        "type": "user",
        "timestamp": _minutes_ago(minutes),
        "message": {"role": "user", "content": "Drive the PR board."},
        "scheduledFireId": "fire-1",
        "turnOrigin": "scheduled",
    }


def _transcript(directory: Path, *entries: dict[str, Any]) -> Path:
    path = directory / "transcript.jsonl"
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
    return path


_OWNER_STOP = {
    "summary": "Blocked on an owner decision",
    "needs_user_input": True,
    "user_input_reason": "Which environment?",
    "user_input_kind": "irreversible",
    "user_input_checked": ["Staging and prod both accept the migration."],
    "user_input_card": {
        "why": "The migration can only run once.",
        "blocker": "Nothing runs until an environment is chosen.",
    },
}


def _reader_without_a_model(text: str) -> InboundReading:
    return read_inbound(text, one_shot=lambda *_args, **_kwargs: None)


class FakeSlack:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.responses: dict[str, dict[str, Any]] = {
            "auth.test": {"ok": True, "user_id": "B_BOT"},
            "conversations.open": {"ok": True, "channel": {"id": OWNER_DM}},
            "conversations.history": {"ok": True, "messages": []},
            "chat.postMessage": {"ok": True, "ts": CARD_TS, "channel": OWNER_DM},
            "chat.getPermalink": {"ok": True, "permalink": "https://slack.invalid/archives/D-USER/p1"},
            "reactions.add": {"ok": True},
            "reactions.get": {"ok": True, "message": {"reactions": []}},
        }
        self.backend = SlackBotBackend(bot_token=BOT, user_id=OWNER, dm_channel_id=OWNER_DM)
        self.thread_posts: list[dict[str, Any]] = []
        self.reply_roots: dict[str, str] = {}

    def respond(self, url: str, **kwargs: Any) -> httpx.Response:
        method = url.rsplit("/", maxsplit=1)[-1]
        payload = dict(kwargs.get("json") or kwargs.get("params") or {})
        self.calls.append((method, payload))
        return httpx.Response(200, json=self._body(method, payload), request=httpx.Request("POST", url))

    def _body(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "chat.postMessage" and payload.get("thread_ts"):
            ts = f"1700000000.{9000 + len(self.thread_posts)}"
            root = self.reply_roots.get(payload["thread_ts"], payload["thread_ts"])
            self.thread_posts.append({**payload, "ts": ts, "user": "B_BOT", "thread_ts": root})
            return {"ok": True, "ts": ts, "channel": payload["channel"]}
        if method == "conversations.replies":
            return {"ok": True, "messages": [p for p in self.thread_posts if p["thread_ts"] == payload["ts"]]}
        return self.responses.get(method, {"ok": True})

    def posted(self) -> list[dict[str, Any]]:
        return [payload for method, payload in self.calls if method == "chat.postMessage"]

    def poster_tick(self) -> list[ScanSignal]:
        return DeferredQuestionPosterScanner(backend=self.backend, user_id=OWNER).scan()

    def owner_replies(self, text: str) -> None:
        event = {
            "type": "message",
            "channel_type": "im",
            "ts": REPLY_TS,
            "user": OWNER,
            "channel": OWNER_DM,
            "text": text,
        }
        with patch.object(slack_inbound, "messaging_from_overlay", return_value=self.backend):
            assert slack_inbound.record_slack_dm("", event)
        AskUserQuestionReplyScanner(backend=self.backend, overlay="", reader=_reader_without_a_model).scan()

    def admin_replies_in_thread(self, row: DeferredQuestion, text: str) -> int:
        """The admin answers under the card in the admin channel; the number of questions the cycle answered."""
        event = {
            "type": "message",
            "channel_type": "channel",
            "ts": REPLY_TS,
            "thread_ts": row.slack_ts,
            "parent_user_id": "B_BOT",
            "user": OWNER,
            "channel": ADMIN_CHANNEL,
            "text": text,
        }
        self.reply_roots[REPLY_TS] = row.slack_ts
        with patch.object(slack_inbound, "messaging_from_overlay", return_value=self.backend):
            slack_inbound.record_slack_dm("", event)
        return run_slack_answer_cycle(
            messaging_resolver=lambda _overlay: self.backend, reader=_reader_without_a_model
        ).answered_question


@pytest.fixture
def slack(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSlack]:
    workspace = FakeSlack()
    slack_inbound.reset_dm_recorders()
    monkeypatch.setattr(SlackHttpClient, "_post_response", _REAL_POST_RESPONSE)
    monkeypatch.setattr(SlackHttpClient, "get", _REAL_GET)
    with (
        patch.object(slack_http.httpx, "post", workspace.respond),
        patch.object(slack_http.httpx, "get", workspace.respond),
    ):
        yield workspace
    slack_inbound.reset_dm_recorders()


@pytest.fixture
def data_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def router(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    module = import_module("hooks.scripts.hook_router")
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(import_module("hooks.scripts.state_files"), "STATE_DIR", state)
    registry = tmp_path / "loop_registry"
    registry.mkdir()
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(registry))
    return module


def _ask_through_the_hook(
    router: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], payload: dict[str, Any]
) -> tuple[int | None, str]:
    state = import_module("hooks.scripts.state_files").STATE_DIR
    monkeypatch.delenv("FACTORY_CLAUDE_STATUSLINE_STATE_DIR", raising=False)
    monkeypatch.setenv("T3_HOOK_STATE_DIR", str(state))
    opt_in(state, payload["session_id"])
    monkeypatch.setattr(sys, "argv", ["hook_router.py", "--event", "PreToolUse"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    exit_code: int | None = None
    try:
        router.main()
    except SystemExit as exited:
        exit_code = exited.code
    return exit_code, capsys.readouterr().out


def _park_the_owner_question() -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, short_description="Choose the migration environment")
    parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")
    record_result_envelope(parked, dict(_OWNER_STOP))
    return parked


def _answer_by_cli(row: DeferredQuestion, _slack: FakeSlack) -> None:
    call_command("questions", "answer", str(row.pk), "staging")


def _answer_by_slack_reply(_row: DeferredQuestion, slack: FakeSlack) -> None:
    slack.owner_replies("staging")


def _model_reading_the_thread_reply(*verdicts: str) -> tuple[list[str], AbstractContextManager[object]]:
    prompts: list[str] = []
    replies = list(verdicts)

    def answer(prompt: str, _spec: object) -> str:
        prompts.append(prompt)
        return replies.pop(0)

    return prompts, patch.object(one_shot, "run_one_shot_strict", answer)


class TestOneAskChannelPerRuntime:
    def test_a_loop_driven_ask_user_question_never_reaches_the_messenger(
        self,
        router: ModuleType,
        slack: FakeSlack,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        """A scheduled fire opened the turn: the ask is denied, and only the parked headless question is posted."""
        _park_the_owner_question()
        transcript = _transcript(tmp_path, _owner_prompt(180), _scheduled_fire(1))

        exit_code, hook_output = _ask_through_the_hook(router, monkeypatch, capsys, _ask_in(transcript))
        slack.poster_tick()
        second_tick = slack.poster_tick()

        assert exit_code == 2
        assert json.loads(hook_output)["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert DeferredQuestion.objects.filter(session_id="s-loop").count() == 1
        posted = [post["text"] for post in slack.posted()]
        assert not any("Which env?" in text for text in posted)
        assert len(posted) == 1
        assert "Which environment?" in posted[0]
        assert second_tick == []

    def test_a_long_attended_investigation_asks_in_the_client_and_posts_nothing(
        self,
        router: ModuleType,
        slack: FakeSlack,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        """The owner opened the turn ten minutes ago on a loop-driving session.

        The modal renders, nothing is recorded.
        """
        transcript = _transcript(tmp_path, _owner_prompt(10))

        exit_code, hook_output = _ask_through_the_hook(router, monkeypatch, capsys, _ask_in(transcript))
        slack.poster_tick()
        slack.poster_tick()

        assert (exit_code, hook_output) == (None, "")
        assert not DeferredQuestion.objects.exists()
        assert slack.posted() == []

    @pytest.mark.parametrize(
        ("answer", "resolved_via"),
        [
            pytest.param(_answer_by_cli, DeferredQuestion.ResolvedVia.LOCAL, id="cli"),
            pytest.param(_answer_by_slack_reply, DeferredQuestion.ResolvedVia.SLACK, id="slack"),
        ],
    )
    def test_an_answer_to_a_client_session_question_is_recorded_and_not_handed_back(
        self,
        answer: Callable[[DeferredQuestion, FakeSlack], None],
        resolved_via: str,
        slack: FakeSlack,
        data_home: Path,
        django_capture_on_commit_callbacks: Callable[..., object],
    ) -> None:
        row = DeferredQuestion.record(
            "Which env?",
            session_id="s-claude",
            tool_use_id="toolu_x",
            generation=1,
            run_id="r1",
            slack_ts=CARD_TS,
            slack_channel=OWNER_DM,
        )

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            answer(row, slack)

        row.refresh_from_db()
        assert (row.answered_at is not None, row.answer_text, row.resolved_via) == (True, "staging", resolved_via)
        assert callbacks
        assert not (data_home / "teatree" / RETIRED_MAILBOX_DIRNAME).exists()
        assert row.applied_at is None

    def test_a_headless_question_is_dmd_once_and_its_reply_resumes_the_parked_task(
        self, slack: FakeSlack, data_home: Path
    ) -> None:
        parked = _park_the_owner_question()
        row = DeferredQuestion.objects.get(parked_task=parked)

        first_tick, second_tick = slack.poster_tick(), slack.poster_tick()

        row.refresh_from_db()
        assert [signal.payload for signal in first_tick] == [{"mirrored": 1, "total": 1}]
        assert second_tick == []
        assert len(slack.posted()) == 1
        assert REPLY_LINE_WITHOUT_OPTIONS in slack.posted()[0]["text"]
        assert (row.slack_ts, row.slack_channel) == (CARD_TS, ADMIN_CHANNEL)
        assert slack.posted()[0]["channel"] == ADMIN_CHANNEL
        assert list(BotPing.objects.values_list("idempotency_key", flat=True)) == [
            f"{MIRROR_KEY_PREFIX}{row.stable_notify_ref}"
        ]

        assert slack.admin_replies_in_thread(row, "Answer: staging") == 1
        assert slack.admin_replies_in_thread(row, "Answer: staging") == 0

        row.refresh_from_db()
        resume = parked.child_tasks.get()
        assert (row.answer_text, row.resolved_via) == ("staging", DeferredQuestion.ResolvedVia.SLACK)
        assert (resume.status, resume.phase) == (Task.Status.PENDING, "planning")
        assert RESUME_ANSWER_PREFIX in resume.execution_reason
        assert PendingChatInjection.objects.count() == 1
        assert not (data_home / "teatree" / RETIRED_MAILBOX_DIRNAME).exists()

    @pytest.mark.usefixtures("data_home")
    def test_an_owner_reply_in_the_thread_of_a_card_without_options_is_the_answer_and_resumes_the_asking_task(
        self,
        slack: FakeSlack,
    ) -> None:
        parked = _park_the_owner_question()
        row = DeferredQuestion.objects.get(parked_task=parked)
        slack.poster_tick()
        row.refresh_from_db()
        prompts, model = _model_reading_the_thread_reply('{"answers": true}')

        with model:
            slack.admin_replies_in_thread(row, "use the secret stores")

        row.refresh_from_db()
        resume = parked.child_tasks.get()
        assert (row.answer_text, row.resolved_via) == ("use the secret stores", DeferredQuestion.ResolvedVia.SLACK)
        assert "use the secret stores" in resume.execution_reason
        assert "Which environment?" in prompts[0]

    @pytest.mark.usefixtures("data_home")
    @pytest.mark.parametrize(
        ("reply", "model_turns"),
        [
            pytest.param("thanks", (), id="thanks"),
            pytest.param("\N{THUMBS UP SIGN}", (), id="thumbs-up"),
            pytest.param("ok, looking into it", ('{"answers": false}',), id="status-remark"),
        ],
    )
    def test_an_acknowledgement_in_the_thread_of_a_card_without_options_leaves_the_card_pending(
        self, slack: FakeSlack, reply: str, model_turns: tuple[str, ...]
    ) -> None:
        parked = _park_the_owner_question()
        row = DeferredQuestion.objects.get(parked_task=parked)
        slack.poster_tick()
        row.refresh_from_db()
        prompts, model = _model_reading_the_thread_reply(*model_turns)

        with model:
            slack.admin_replies_in_thread(row, reply)

        row.refresh_from_db()
        assert (row.is_pending, row.answer_text) == (True, "")
        assert not parked.child_tasks.filter(execution_reason__startswith=RESUME_ANSWER_PREFIX).exists()
        assert len(prompts) == len(model_turns)

    @pytest.mark.usefixtures("data_home")
    def test_a_thread_reply_waits_for_the_next_tick_while_no_model_can_read_it(self, slack: FakeSlack) -> None:
        parked = _park_the_owner_question()
        row = DeferredQuestion.objects.get(parked_task=parked)
        slack.poster_tick()
        row.refresh_from_db()

        slack.admin_replies_in_thread(row, "use the secret stores")

        row.refresh_from_db()
        assert (row.is_pending, row.answer_text) == (True, "")
        assert parked.child_tasks.count() == 0

    @pytest.mark.usefixtures("data_home")
    def test_a_question_in_the_thread_of_a_card_without_options_is_discussion_and_the_card_stays_pending(
        self,
        slack: FakeSlack,
    ) -> None:
        parked = _park_the_owner_question()
        row = DeferredQuestion.objects.get(parked_task=parked)
        slack.poster_tick()
        row.refresh_from_db()
        prompts, model = _model_reading_the_thread_reply('{"answers": true}')

        with model:
            slack.admin_replies_in_thread(row, "which secret stores do you mean?")

        row.refresh_from_db()
        assert (row.is_pending, row.answer_text) == (True, "")
        assert not parked.child_tasks.filter(execution_reason__startswith=RESUME_ANSWER_PREFIX).exists()
        assert prompts == []

    @pytest.mark.usefixtures("data_home")
    def test_a_top_level_reply_to_a_card_without_options_is_not_read_as_its_answer(self, slack: FakeSlack) -> None:
        parked = _park_the_owner_question()
        row = DeferredQuestion.objects.get(parked_task=parked)
        slack.poster_tick()
        row.refresh_from_db()
        prompts, model = _model_reading_the_thread_reply('{"answers": true}')

        with model:
            slack.owner_replies("use the secret stores")

        row.refresh_from_db()
        assert (row.is_pending, row.answer_text) == (True, "")
        assert prompts == []
