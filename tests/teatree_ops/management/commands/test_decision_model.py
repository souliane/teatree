"""``decision_model``: both backends over a file of synthetic cases, and the decision model over the recorded ones."""

import json
import re
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone

from teatree.agents import one_shot
from teatree.agents.decision import Kind
from teatree.core.models import IncomingEvent, IntentClassification, PendingChatInjection
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.question_text import BUTTON_ANSWER_NOTE
from teatree.core.telemetry.decision_record import Comparison, DecisionLedger, Source
from teatree.ops.management.commands.decision_model import Via
from teatree.ops.models import Operator
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows, trusted
from tests._owner_aliases import register_owner_aliases
from tests.factories import IncomingEventFactory

CASES = [
    {
        "question": "The nightly job failed twice. Run it again?",
        "options": [
            {"label": "run again", "description": "Start the job once more."},
            {"label": "keep it off", "description": "Leave the job stopped.", "recommended": True},
        ],
        "reply": "yes, once more",
        "gold": "run again",
    },
    {"kind": "settles", "question": "Which branch should the hotfix target?", "reply": "thanks", "gold": "open"},
    {"kind": "intent", "reply": "the staging box restarted overnight", "sender": "U0OWNER", "gold": "fyi"},
]
MODEL_SAYS = {
    "The nightly job": choosing("1", {"1": 0.95, "2": 0.03, "3": 0.02}),
    "Which branch": choosing("2", {"1": 0.45, "2": 0.55}),
    "the staging box": choosing("5", {"5": 0.98, "6": 0.002, "7": 0.01}),
}
LLM_SAYS = {
    "Question: The nightly": '{"option": 1}',
    "Question: Which branch": '{"answers": true}',
    "the staging box": '{"intent": "fyi", "answerable": false, "work_summary": "", "rationale": "x"}',
}


def _model(request: httpx2.Request) -> httpx2.Response:
    state = json.loads(request.content)["state"]
    return next(answer for words, answer in MODEL_SAYS.items() if words in state)(request)


def _language_model(prompt: str, _spec: object, **_turn: object) -> str:
    return next(answer for start, answer in LLM_SAYS.items() if prompt.startswith(start))


def _cases(tmp: Path) -> Path:
    path = tmp / "cases.jsonl"
    path.write_text("\n".join(json.dumps(case) for case in CASES) + "\n", encoding="utf-8")
    return path


class TestCompare(TestCase):
    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path) -> None:
        self.tmp = tmp_path

    def setUp(self) -> None:
        Operator.objects.create(gitlab_handle="owner", role="admin", slack_id="U0OWNER")

    def test_both_backends_answer_every_case_and_the_summary_scores_them(self) -> None:
        out = StringIO()

        with (
            trusted(Kind.OPTION),
            DecisionModelStub(_model).serving("no"),
            patch.object(one_shot, "run_one_shot_strict", side_effect=_language_model),
        ):
            call_command("decision_model", "compare", str(_cases(self.tmp)), "--via", Via.BOTH, stdout=out)

        lines = out.getvalue().splitlines()
        assert lines[0].startswith("1. option | llm: run again ")
        assert "model: run again " in lines[0]
        assert "sure enough to decide" in lines[0]
        assert "run again=0.95" in lines[0]
        assert "llm: settled " in lines[1]
        assert "model: open " in lines[1]
        assert "sure enough" not in lines[1]
        assert "llm: fyi " in lines[2]
        assert "sure enough to decide" in lines[2]
        assert lines[3:5] == ["cases: 3", "agreement: 2/3"]
        assert lines[5].startswith("llm: accuracy 2/3, p50 ")
        assert lines[6].startswith("model: accuracy 3/3, p50 ")
        assert lines[7] == "model sure enough to decide: 2, accuracy 2/2"
        assert recorded_rows() == []

    def test_the_model_alone_needs_its_url(self) -> None:
        with DecisionModelStub().serving("no", url=""), pytest.raises(CommandError, match="no URL"):
            call_command("decision_model", "compare", str(_cases(self.tmp)), "--via", Via.MODEL)

    def test_a_malformed_case_is_refused_naming_its_line(self) -> None:
        intent = json.dumps({"kind": "intent", "reply": "the staging box restarted overnight"})
        twins = {"question": "Which way?", "options": [{"label": "go"}, {"label": "go"}], "reply": "the second"}
        for broken in ("{not json", json.dumps({"question": "Run it again?"}), json.dumps(twins)):
            path = self.tmp / "cases.jsonl"
            path.write_text(f"{intent}\n{broken}\n", encoding="utf-8")
            with (
                self.subTest(broken=broken),
                DecisionModelStub().serving("no"),
                patch.object(one_shot, "run_one_shot_strict", side_effect=_language_model),
                pytest.raises(CommandError, match="case 2"),
            ):
                call_command("decision_model", "compare", str(path), "--via", Via.LLM, stdout=StringIO())

    def test_a_cases_file_that_cannot_be_read_is_refused_by_name(self) -> None:
        (self.tmp / "latin-1-cases.jsonl").write_bytes(b'{"kind": "intent", "reply": "caf\xe9"}\n')
        for name in ("no-such-cases.jsonl", "latin-1-cases.jsonl"):
            with (
                self.subTest(name=name),
                DecisionModelStub().serving("no"),
                pytest.raises(CommandError, match=re.escape(name)),
            ):
                call_command("decision_model", "compare", str(self.tmp / name), "--via", Via.LLM, stdout=StringIO())


ANSWERED = timezone.now()
REPLAYED = {
    "Owner's reply: leave it for now": choosing("2", {"1": 0.03, "2": 0.95, "3": 0.02}),
    "Owner's reply: sure, give it one more go tonight": choosing("3", {"1": 0.05, "2": 0.05, "3": 0.9}),
    "Owner's reply: the release branch": choosing("1", {"1": 0.97, "2": 0.02, "3": 0.01}),
    "the staging box restarted overnight": choosing("5", {"5": 0.98, "6": 0.02}),
    "the login page still shows the old logo": choosing("5", {"3": 0.05, "5": 0.95}),
    "Owner's reply: whatever you think is best": choosing("3", {"1": 0.1, "3": 0.9}),
}


# The rules read every owner message: the model agrees with each, sure, that it orders nothing and asks for no rule.
_RULED = choosing("2", {"2": 0.99, "1": 0.01})


_OWNER = "U0OWNER"
_COLLEAGUE = "U0COLLEAGUE"


def _replayed(request: httpx2.Request) -> httpx2.Response:
    state = json.loads(request.content)["state"]
    if state.startswith(("The owner's message:", "The message:")):
        return _RULED(request)
    return next(answer for words, answer in REPLAYED.items() if state.endswith(words))(request)


def _scores(out: StringIO) -> list[str]:
    return [line for line in out.getvalue().splitlines() if " cost: " not in line]


def _card(
    answer: str,
    minutes_ago: int,
    *,
    said: str = "",
    said_before: timedelta = timedelta(minutes=1),
    options: object = CASES[0]["options"],
    question: object = CASES[0]["question"],
    via: str = DeferredQuestion.ResolvedVia.SLACK,
) -> DeferredQuestion:
    answered = ANSWERED - timedelta(minutes=minutes_ago)
    if said:
        IncomingEventFactory(actor=_OWNER, body=said, received_at=answered - said_before, channel_ref="D1")
    card = DeferredQuestion.objects.create(
        question=question,
        audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        options_json=json.dumps(options) if options else "",
        answered_at=answered,
        answer_text=answer,
        resolved_via=via,
        slack_channel="D1",
        slack_ts=f"{minutes_ago}.1",
    )
    DeferredQuestionAudit.objects.create(question=card, action="answered", resolver_id=f"{via}:U0OWNER")
    return card


def _message(ts: str, text: str, kind: str, *, actor: str = _OWNER) -> None:
    yesterday = ANSWERED - timedelta(1)
    PendingChatInjection.objects.create(channel="D1", slack_ts=ts, text=text, answer_kind=kind, received_at=yesterday)
    IncomingEventFactory(idempotency_key=f"slack:D1:{ts}", actor=actor, body=text, received_at=yesterday)


class TestReplay(TestCase):
    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path) -> None:
        self.tmp = tmp_path

    def setUp(self) -> None:
        Operator.objects.create(gitlab_handle="owner", role="admin", slack_id=_OWNER)

    def test_the_owners_own_replies_and_messages_are_asked_again_and_scored_counts_only(self) -> None:
        _card("keep it off", 80, said="leave it for now")
        _card("run again", 70, said="sure, give it one more go tonight")
        clicked = _card("run again", 60, said="run again")
        DeferredQuestionAudit.objects.create(question=clicked, action="answered", note=BUTTON_ANSWER_NOTE)
        _card("keep it off", 50, said="keep it off")
        _card("the release branch", 40, said="the release branch", options=[], question="Which branch?")
        _card("run again\nthe brief an operator session pasted", 30, via=DeferredQuestion.ResolvedVia.OPERATOR)
        _card("keep it off", 20, said="too early to count", said_before=timedelta(minutes=3))
        _card("keep it off", 10, said="leave it for now")
        _message("600.1", "the staging box restarted overnight", PendingChatInjection.AnswerKind.ACK)
        _message("601.1", "the login page still shows the old logo", PendingChatInjection.AnswerKind.DELEGATED)
        _message(
            "602.1",
            "could someone check the flaky test",
            PendingChatInjection.AnswerKind.DELEGATED,
            actor=_COLLEAGUE,
        )
        for ts, text, moment in (
            ("700.1", "the job log shows a full disk", ANSWERED - timedelta(minutes=140)),
            ("701.1", "a message after the answer", ANSWERED + timedelta(hours=1)),
        ):
            PendingChatInjection.objects.create(channel="D1", slack_ts=ts, text=text, received_at=moment)
        out = StringIO()

        with (
            DecisionModelStub(_replayed).serving("no") as model,
            patch.object(one_shot, "run_one_shot_strict") as llm,
            patch.object(one_shot, "run_one_shot") as best_effort_llm,
        ):
            call_command("decision_model", "replay", stdout=out)

        assert _scores(out) == [
            "option: 2 cases, agreement 1/2, sure and wrong 0, unclear 1, errors 0, safe from confidence 0.95, "
            "safe from probability 0.95",
            "option held out: threshold 0.95 from the other half, right 0, wrong 0, asked again 1, rightly none 0",
            "settles: 1 cases, agreement 1/1, sure and wrong 0, unclear 0, errors 0, safe from confidence 0.97, "
            "safe from probability 0.97",
            "settles held out: threshold 0.97 from the other half, right 0, wrong 0, asked again 0, rightly none 0",
            "intent: 2 cases, agreement 1/2, sure and wrong 1, unclear 0, errors 0, safe from confidence 0.98, "
            "safe from probability 0.98",
            "intent held out: threshold 0.98 from the other half, right 0, wrong 0, asked again 1, rightly none 0",
            "standing_rule: 8 cases, agreement 8/8, sure and wrong 0, unclear 0, errors 0, safe from confidence 0.99, "
            "safe from probability 0.99",
            "standing_rule held out: threshold 0.99 from the other half, right 4, wrong 0, asked again 0, "
            "rightly none 0",
            "merge_order: 8 cases, agreement 8/8, sure and wrong 0, unclear 0, errors 0, safe from confidence 0.99, "
            "safe from probability 0.99",
            "merge_order held out: threshold 0.99 from the other half, right 4, wrong 0, asked again 0, rightly none 0",
            "option passed over: a button 1, read without a model 1, answered via operator 1, "
            "no owner message before the answer 1, a duplicate 1",
            "standing_rule passed over: a duplicate 1",
            "merge_order passed over: a duplicate 1",
        ]
        assert "option cost: median " in out.getvalue()
        assert out.getvalue().count(", input tokens 4800") == 2
        assert len(model.requests) == 21
        llm.assert_not_called()
        best_effort_llm.assert_not_called()
        assert recorded_rows() == []
        assert not any(words in out.getvalue() for words in REPLAYED)
        states = [body["state"] for body in model.bodies]
        (first,) = [state for state in states if state.endswith("Owner's reply: leave it for now")]
        assert "the job log shows a full disk" in first
        assert not any("a message after the answer" in state for state in states)
        (second,) = [state for state in states if state.endswith("Owner's reply: sure, give it one more go tonight")]
        assert "owner wrote: leave it for now | settled: keep it off" in second

    def test_the_replay_asks_the_api_and_model_it_is_given_else_the_configured_ones(self) -> None:
        _card("the release branch", 40, said="the release branch", options=[], question="Which branch?")
        url = "https://decision.example.invalid/run/{model}"

        for named, asked in (({}, "clef-2"), ({"model": "another-model"}, "another-model")):
            with self.subTest(named=named), DecisionModelStub(choosing("1", {"1": 0.9})).serving("no") as model:
                call_command("decision_model", "replay", url=url, **named, stdout=StringIO())

                asks = {(json.loads(request.content)["model"], request.url.path) for request in model.requests}
                assert asks == {(asked, f"/run/{asked}")}

    def test_the_kinds_that_keep_no_input_are_scored_on_the_pairs_both_models_answered_live(self) -> None:
        ledger = DecisionLedger()
        for llm, model, confidence, probability in ((1, 1, 0.6, 0.93), (1, 2, 0.4, 0.71), (2, 0, 0.8, 0.8)):
            ledger.append(
                Comparison(
                    kind=Kind.TICKET_WANTED,
                    fingerprint="0123456789abcdef",
                    mode="assess",
                    used=Source.LLM,
                    llm_choice=llm,
                    model_choice=model,
                    model_probability=probability,
                    model_confidence=confidence,
                    model_ms=40,
                    input_tokens=500,
                )
            )
        out = StringIO()

        with DecisionModelStub().serving("no"):
            call_command("decision_model", "replay", stdout=out)

        assert out.getvalue().splitlines() == [
            "ticket_wanted live pairs: 3 cases, agreement 1/3, sure and wrong 0, unclear 1, errors 0, "
            "safe from confidence 0.60, safe from probability 0.93",
            "ticket_wanted live pairs held out: threshold 0.93 from the other half, right 0, wrong 0, asked again 1, "
            "rightly none 0",
            "ticket_wanted live pairs cost: median 40 ms, input tokens 1500",
        ]

    def test_independent_labels_replace_the_record_and_the_reader_in_use_is_scored_beside(self) -> None:
        first = _card("keep it off", 80, said="leave it for now")
        _card("run again", 70, said="sure, give it one more go tonight")
        none_settled = _card("whatever you think is best", 60, said="whatever you think is best")
        labels = self.tmp / "labels.json"
        labels.write_text(
            json.dumps(
                {
                    "option": {str(first.pk): "keep it off", str(none_settled.pk): "unclear"},
                    "intent": {str(first.pk): "noise"},
                }
            )
        )
        out = StringIO()

        with (
            DecisionModelStub(_replayed).serving("no"),
            patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 2}') as llm,
        ):
            call_command("decision_model", "replay", labels=labels, reader=True, stdout=out)

        lines = _scores(out)
        assert lines[0].startswith("option: 2 cases, agreement 2/2, ")
        assert lines[2].startswith("option as recorded: 2 cases, agreement 2/2, ")
        assert lines[4].startswith("option reader: 2 cases, agreement 1/2, ")
        assert lines[6:] == [
            "option passed over: no independent label 1",
            "standing_rule passed over: no independent label 3",
            "merge_order passed over: no independent label 3",
        ]
        assert llm.call_count == 2

    def test_each_rule_is_asked_about_the_words_it_read_and_its_record_is_scored_beside_the_labels(self) -> None:
        factory, standing, merge = (
            IncomingEventFactory(actor=_OWNER, body=words)
            for words in ("factory: always open drafts", "my standing rule is that drafts come first", "merge it")
        )
        free = IncomingEventFactory(actor=_COLLEAGUE, body="can you fix the export?")
        IntentClassification.objects.create(event=free, intent="task", confidence=0.85, rationale="imperative")
        joined = IncomingEventFactory(actor=_COLLEAGUE, body="joined", payload_json={"event": {"type": "team_join"}})
        IntentClassification.objects.create(event=joined, intent="noise", confidence=0.95, rationale="noise")
        register_owner_aliases("owner")
        asked = IncomingEventFactory(
            source=IncomingEvent.Source.GITHUB,
            actor="a-contributor",
            body="can you fix the export?",
            payload_json={"repository": {"html_url": "https://github.example/owner/tools"}},
        )
        IntentClassification.objects.create(event=asked, intent="task", confidence=0.85, rationale="imperative")
        labels = self.tmp / "labels.json"
        labels.write_text(
            json.dumps(
                {
                    "standing_rule": {str(factory.pk): "standing", str(standing.pk): "standing", str(merge.pk): "once"},
                    "merge_order": {str(merge.pk): "orders"},
                    "event_intent": {str(asked.pk): "task"},
                }
            )
        )
        out = StringIO()

        with DecisionModelStub(choosing("1", {"1": 0.97, "2": 0.03})).serving("no") as model:
            call_command("decision_model", "replay", labels=labels, stdout=out)

        lines = _scores(out)
        for expected in (
            "standing_rule: 3 cases, agreement 2/3, sure and wrong 1, ",
            "standing_rule as recorded: 3 cases, agreement 2/3, ",
            "merge_order: 1 cases, agreement 1/1, ",
            "merge_order as recorded: 1 cases, agreement 1/1, ",
            "event_intent: 1 cases, agreement 0/1, sure and wrong 1, ",
            "event_intent as recorded: 1 cases, agreement 1/1, ",
        ):
            assert any(line.startswith(expected) for line in lines), expected
        assert "merge_order passed over: no independent label 2" in lines
        assert "event_intent passed over: written by someone other than the owner 1, decided by its source 1" in lines
        assert [body["state"] for body in model.bodies].count("The message:\ncan you fix the export?") == 1
        assert len(model.requests) == 5

    def test_without_a_url_nothing_is_asked(self) -> None:
        with DecisionModelStub().serving("no", url=""), pytest.raises(CommandError, match="no URL"):
            call_command("decision_model", "replay", stdout=StringIO())


_REPOSITORY = "https://gitlab.com/owner/tools"
EVALUATED = {
    "review.jsonl": [
        {
            "kind": "comment_machinery",
            "text": "Retried by the factory; please check the migration.",
            "gold": "tool or process",
        },
        {"kind": "shell_permission", "command": "git status", "gold": ["allow", "ask"]},
        {"kind": "failure_family", "error": "the export stopped: password=hunter2-long-enough", "gold": "work"},
    ],
    "owner.jsonl": [
        {"kind": "intent", "reply": "the staging box restarted overnight", "gold": "instruction"},
        {**CASES[0], "kind": "option"},
    ],
}
EVALUATED_SAYS = {
    "Retried by [[the factory]]": choosing("2", {"2": 0.9}),
    "git status": choosing("1", {"1": 0.95}),
    "the staging box": choosing("5", {"5": 0.98}),
    "The nightly job": choosing("1", {"1": 0.95}),
}


def _evaluated(request: httpx2.Request) -> httpx2.Response:
    state = json.loads(request.content)["state"]
    return next(answer for words, answer in EVALUATED_SAYS.items() if words in state)(request)


class TestEvaluate(TestCase):
    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path) -> None:
        self.tmp = tmp_path

    def setUp(self) -> None:
        register_owner_aliases("owner")
        Operator.objects.create(gitlab_handle="owner", role="admin", slack_id=_OWNER)

    def _write(self, files: dict[str, list[dict]]) -> Path:
        for name, cases in files.items():
            (self.tmp / name).write_text("\n".join(json.dumps(case) for case in cases) + "\n", encoding="utf-8")
        return self.tmp

    def test_each_kind_is_scored_against_its_gold_answers_and_tried_at_its_own_threshold(self) -> None:
        out = StringIO()

        with DecisionModelStub(_evaluated).serving("no") as model:
            call_command(
                "decision_model", "evaluate", str(self._write(EVALUATED)), "--repository", _REPOSITORY, stdout=out
            )

        lines = out.getvalue().splitlines()
        assert any(line.startswith("comment_machinery: 1 cases, agreement 1/1, sure and wrong 0") for line in lines)
        assert "comment_machinery at its threshold 0.80: sure 1, right 1, wrong 0" in lines
        assert "shell_permission at its threshold 0.80: sure 1, right 1, wrong 0" in lines
        assert "intent at its threshold 0.96: sure 1, right 0, wrong 1" in lines
        assert "option: no threshold" in lines
        assert any(line.startswith("failure_family: 1 cases, agreement 0/0, sure and wrong 0") for line in lines)
        assert lines[-1] == "model errors: withheld 1"
        sent = [body["state"] for body in model.bodies]
        assert len(sent) == 4
        assert any("the staging box restarted overnight" in state for state in sent)
        assert all("hunter2" not in state for state in sent)
        assert recorded_rows() == []

    def test_a_case_with_no_gold_answer_or_no_builder_is_refused_naming_its_file_and_line(self) -> None:
        good = {"kind": "shell_permission", "command": "git status", "gold": "allow"}
        for broken in ({"kind": "shell_permission", "command": "ls"}, {"kind": "second_opinion", "gold": "safe"}):
            with (
                self.subTest(broken=broken),
                DecisionModelStub(_evaluated).serving("no"),
                pytest.raises(CommandError, match=re.escape("broken.jsonl:2")),
            ):
                call_command(
                    "decision_model",
                    "evaluate",
                    str(self._write({"broken.jsonl": [good, broken]})),
                    "--repository",
                    _REPOSITORY,
                    stdout=StringIO(),
                )
