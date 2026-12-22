import json
import stat
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.modelkit.answer_text import qualified_answer
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import ConfigSetting, DeferredQuestion
from teatree.loop.inbound_reading import ReadingSource, read_inbound
from teatree.owner_asks import option_reading
from tests.teatree_agents.test_sdk_message_buffer import FakeCliHarness

pytestmark = pytest.mark.django_db

_TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
_FAKE_CLAUDE_CLI = """
import json
import os
import sys

REPLIES = json.loads({replies})
SIGNED_OUT = [
    {{"type": "assistant", "session_id": "s", "error": "authentication_failed",
      "message": {{"role": "assistant", "model": "m", "content": [{{"type": "text", "text": "Not logged in \\u00b7 Please run /login"}}]}}}},
    {{"type": "result", "subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": True,
      "num_turns": 1, "session_id": "s", "total_cost_usd": 0.0, "usage": {{}}, "result": "Not logged in \\u00b7 Please run /login"}},
]


def emit(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()


for raw in sys.stdin:
    message = json.loads(raw)
    if message["type"] == "control_request":
        emit({{"type": "control_response", "response": {{"subtype": "success", "request_id": message["request_id"], "response": {{}}}}}})
    elif message["type"] == "user":
        for reply in REPLIES if os.environ.get("{token_var}") else SIGNED_OUT:
            emit(reply)
"""


def _assistant(text: str, *, error: str | None = None) -> dict[str, object]:
    message: dict[str, object] = {
        "type": "assistant",
        "session_id": "s",
        "message": {"role": "assistant", "model": "m", "content": [{"type": "text", "text": text}]},
    }
    return message | ({"error": error} if error else {})


def _result(*, is_error: bool = False) -> dict[str, object]:
    return {
        "type": "result",
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": is_error,
        "num_turns": 1,
        "session_id": "s",
        "total_cost_usd": 0.0,
        "usage": {},
        "result": "",
    }


type InstallCli = Callable[..., None]


@pytest.fixture(autouse=True)
def signed_out_box(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_TOKEN_VAR, raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InstallCli:
    def install(*replies: dict[str, object]) -> None:
        path = tmp_path / "claude"
        script = _FAKE_CLAUDE_CLI.format(replies=json.dumps(json.dumps(replies)), token_var=_TOKEN_VAR)
        path.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setattr("teatree.agents.one_shot.resolve_harness", lambda: FakeCliHarness(path))

    return install


def _pin(provider: str) -> None:
    ConfigSetting.objects.set_value("agent_harness_provider", provider)
    ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", ["anthropic/account/oauth"])


def _plan_token_in_the_pass_store() -> AbstractContextManager[object]:
    return patch("teatree.llm.credentials.read_pass", return_value="oauth-from-pass")


_OPTIONS = (
    CardOption("Approve one test order", "One order is placed in the live shop.", recommended=True),
    CardOption("Not now", "No order is placed."),
)
_TYPED_REPLY = "yes, one order for the sample product"


def _card() -> DeferredQuestion:
    card = QuestionCard(
        about=CardSubject.factory("The widget rollout plan"),
        decision=AdminDecision.IRREVERSIBLE,
        checked=("The shop cannot delete an order.",),
        blocker="No approval yet for a live order.",
        why="A placed order stays in the books.",
        options=_OPTIONS,
    )
    return DeferredQuestion.record(
        "May one test order be placed?", card=card, slack_channel="D0DEMOOWNER", slack_ts="1800000000.000100"
    )


def _typed_reply_is_read(question: DeferredQuestion) -> str | None:
    return option_reading.answer_in_words(
        _TYPED_REPLY,
        question,
        reader=partial(read_inbound, one_shot=lambda *_args, **_kwargs: None),
        live_options=json.loads(question.options_json),
    )


class TestTheConsumersOfTheTurn:
    def test_a_typed_reply_is_read_by_the_model_once_the_turn_signs_in(self, cli: InstallCli) -> None:
        cli(_assistant('{"option": 1}'), _result())
        _pin("subscription_oauth")

        with _plan_token_in_the_pass_store():
            assert _typed_reply_is_read(_card()) == qualified_answer("Approve one test order", _TYPED_REPLY)

    def test_a_refused_login_is_named_not_reported_as_an_unusable_answer(self, cli: InstallCli) -> None:
        cli(_assistant('{"option": 1}'), _result())

        with pytest.raises(option_reading.OptionReadingCredentialError, match="authentication_failed"):
            _typed_reply_is_read(_card())

    def test_an_inbound_message_is_read_by_the_model_once_the_turn_signs_in(self, cli: InstallCli) -> None:
        reading = '{"intent": "instruction", "answerable": false, "work_summary": "order a sample", "rationale": "x"}'
        cli(_assistant(reading), _result())
        _pin("subscription_oauth")

        with _plan_token_in_the_pass_store():
            assert read_inbound(_TYPED_REPLY).source is ReadingSource.MODEL

    def test_a_signed_out_box_still_routes_an_inbound_message_by_the_heuristic(self, cli: InstallCli) -> None:
        cli(_assistant("{}"), _result())

        assert read_inbound(_TYPED_REPLY).source is ReadingSource.HEURISTIC
