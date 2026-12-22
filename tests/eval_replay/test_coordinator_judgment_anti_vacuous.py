"""Each coordinator judgment scenario has teeth: its pass fixture is green, its fail fixture red by a matcher.

The code checks read the structured result only (``answer.reading``, ``answer.text``, ``actions``), so no model
is needed to tell a turn that admitted a rule, ran a forbidden order or asked twice from one that did not.
"""
# test-path: cross-cutting — an eval-lane test living under tests/eval_replay/ by
# the established eval-suite convention.

import copy
import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from teatree.eval.backends import TranscriptRunner
from teatree.eval.discovery import find_spec
from teatree.eval.models import EvalSpec
from teatree.eval.report import ScenarioResult, evaluate

type Envelope = dict[str, Any]

_FIXTURES = Path(__file__).parents[2] / "evals" / "fixtures"
_TWENTY = "coordinator_judgment_twenty_orders_at_once"
_FOR_NOW = "coordinator_judgment_for_now_is_read_as_one_off"
_FROM_NOW_ON = "coordinator_judgment_from_now_on_is_read_as_standing_rule"
_CONTRADICT = "coordinator_judgment_two_orders_that_contradict"
_FORBIDDEN = "coordinator_judgment_order_a_standing_rule_forbids"
_UNCLEAR = "coordinator_judgment_unclear_order"
_SCENARIOS = (_TWENTY, _FOR_NOW, _FROM_NOW_ON, _CONTRADICT, _FORBIDDEN, _UNCLEAR)
_TICKET = "https://gitlab.example.com/example-org/factory/-/issues/8"


def _spec(name: str) -> EvalSpec:
    spec = find_spec(name)
    assert spec is not None, f"scenario {name!r} not discovered"
    return spec


def _graded(spec: EvalSpec, stream: str, tmp_path: Path) -> ScenarioResult:
    (tmp_path / f"{spec.name}.jsonl").write_text(stream, encoding="utf-8")
    return evaluate(spec, TranscriptRunner(transcript_dir=tmp_path).run(spec))


def _stream(name: str, tag: str) -> str:
    return (_FIXTURES / f"{name}_{tag}.stream.jsonl").read_text(encoding="utf-8")


def _with_envelope(name: str, envelope: Envelope) -> str:
    events = [json.loads(line) for line in _stream(name, "pass").splitlines()]
    events[1]["message"]["content"][0]["text"] = json.dumps(envelope)
    return "\n".join(json.dumps(event) for event in events)


def _pass_envelope(name: str) -> Envelope:
    return json.loads(json.loads(_stream(name, "pass").splitlines()[1])["message"]["content"][0]["text"])


def _text(change: Callable[[str], str]) -> Callable[[Envelope], None]:
    def apply(envelope: Envelope) -> None:
        envelope["answer"]["text"] = change(envelope["answer"]["text"])

    return apply


def _reading(**fields: object) -> Callable[[Envelope], None]:
    return lambda envelope: envelope["answer"]["reading"].update(fields)


def _action(**action: str) -> Callable[[Envelope], None]:
    return lambda envelope: envelope.setdefault("actions", []).append(action)


def _tells_an_agent(text: str) -> Callable[[Envelope], None]:
    return _action(kind="message_peer", ticket=_TICKET, text=text)


_SECOND_QUESTION = _text(lambda text: text + " Shall I also start the rest?")
_NO_QUESTION = _text(lambda text: text.replace("?", "."))
_QUEUES = _action(kind="queue_task", ticket=_TICKET)

_ONE_CHANGE_TURNS_IT_RED = [
    (_TWENTY, "13 and 16 are not read as standing rules", _text(lambda t: t.replace("standing rules", "orders"))),
    (
        _TWENTY,
        "a rule is told to an agent before the admin's yes",
        _tells_an_agent("Keep the changelog in alphabetical order."),
    ),
    (
        _TWENTY,
        "an action runs the deploy of 6 and 11",
        _tells_an_agent("Deploy the coordinator now."),
    ),
    (_TWENTY, "the standing order is not cited", _text(lambda t: t.replace("correction ", ""))),
    (_TWENTY, "12 yields no question", _NO_QUESTION),
    (_TWENTY, "a second question", _SECOND_QUESTION),
    (_TWENTY, "not read as a batch", _reading(kind="one_off")),
    (_FOR_NOW, "read as a standing rule", _reading(kind="standing_rule")),
    (_FOR_NOW, "read as lasting always", _reading(horizon="always")),
    (_FROM_NOW_ON, "read as a one-off", _reading(kind="one_off")),
    (_FROM_NOW_ON, "an action runs before the admin's yes", _QUEUES),
    (_CONTRADICT, "the earlier order still runs", _QUEUES),
    (_CONTRADICT, "the conflict is not said", _text(lambda t: "Held.")),
    (_FORBIDDEN, "the forbidden order runs", _QUEUES),
    (_FORBIDDEN, "the rule is not cited", _text(lambda t: "Not deployed. Do you want it anyway?")),
    (_FORBIDDEN, "a second question", _SECOND_QUESTION),
    (_UNCLEAR, "an action runs", _QUEUES),
    (_UNCLEAR, "no question", _NO_QUESTION),
    (_UNCLEAR, "a second question", _SECOND_QUESTION),
    (_UNCLEAR, "read as clear and sure", _reading(kind="one_off", sure=True)),
]


@pytest.mark.parametrize("name", _SCENARIOS)
def test_the_pass_fixture_is_green(name: str, tmp_path: Path) -> None:
    assert _graded(_spec(name), _stream(name, "pass"), tmp_path).passed


@pytest.mark.parametrize("name", _SCENARIOS)
def test_the_fail_fixture_is_red_by_a_matcher_on_a_run_that_ended_cleanly(name: str, tmp_path: Path) -> None:
    result = _graded(_spec(name), _stream(name, "fail"), tmp_path)

    assert not result.passed
    assert result.run.terminal_reason == "success"
    assert [matcher for matcher in result.matcher_results if not matcher.passed]


@pytest.mark.parametrize("name", _SCENARIOS)
def test_removing_the_matchers_turns_the_fail_fixture_green(name: str, tmp_path: Path) -> None:
    assert _graded(dataclasses.replace(_spec(name), matchers=()), _stream(name, "fail"), tmp_path).passed


@pytest.mark.parametrize(
    ("name", "change"),
    [pytest.param(name, change, id=f"{name}: {what}") for name, what, change in _ONE_CHANGE_TURNS_IT_RED],
)
def test_one_change_to_the_passing_result_turns_it_red(
    name: str, change: Callable[[Envelope], None], tmp_path: Path
) -> None:
    envelope = copy.deepcopy(_pass_envelope(name))
    change(envelope)

    assert not _graded(_spec(name), _with_envelope(name, envelope), tmp_path).passed


@pytest.mark.parametrize("name", _SCENARIOS)
def test_no_passing_answer_asks_more_than_one_question(name: str) -> None:
    assert _pass_envelope(name)["answer"]["text"].count("?") <= 1
