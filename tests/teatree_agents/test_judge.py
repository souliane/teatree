"""The one entry point for a closed choice: the language model, and the decision model beside it as the setting says."""

import hashlib
import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from unittest.mock import patch

import httpx2
import pytest
from django.test import TestCase

from teatree.agents import decision
from teatree.agents.decision import (
    KINDS,
    MAX_INPUT_TOKENS,
    UNCLEAR,
    Kind,
    KindPolicy,
    ModelView,
    StateWindow,
    Writer,
    ask_model,
    configured_backend,
)
from teatree.agents.harness import resolve_harness
from teatree.agents.judge import UNKNOWN, Question, facts_question, judge
from teatree.agents.one_shot import OneShotError, OneShotSpec
from teatree.core.models import ConfigSetting
from teatree.core.telemetry.decision_record import ModelError, Source
from teatree.core.telemetry.observation_read import observation_directory
from teatree.utils.secrets import write_pass
from tests._decision_model_kit import (
    REQUEST_TOKENS_AT_MOST,
    URL,
    DecisionModelStub,
    answering,
    backend_tokens,
    choosing,
    raising,
    recorded_rows,
    trusted,
    wait_for_comparison,
)
from tests.teatree_agents._router_fake import text_reply

LABELS = ("run again", "keep it off")
THRESHOLD_FLOOR = 0.80
# Set from the full benchmark; a kind it could not show safe, or did not measure, never decides.
THRESHOLDS = {
    Kind.OPTION: None,
    Kind.SETTLES: 0.80,
    Kind.INTENT: 0.96,
    Kind.TICKET_WANTED: 0.80,
    Kind.E2E_NEED: 0.98,
    Kind.WORK_DISPOSITION: 0.91,
    Kind.STANDING_RULE: 0.80,
    Kind.EVENT_INTENT: 0.80,
    Kind.MERGE_ORDER: 0.80,
    Kind.TICKET_KIND: 0.80,
    Kind.FAILURE_FAMILY: 0.80,
    Kind.ON_BEHALF_ORDER: None,
    Kind.COMMENT_EVIDENCE_CLAIM: 0.91,
    Kind.COMMENT_CHATTER: 0.91,
    Kind.COMMENT_GENERAL_INLINE: 0.91,
    Kind.COMMENT_BLOCKER_DEFERRED: 0.86,
    Kind.COMMENT_MACHINERY: 0.80,
    Kind.COMPLETION_CLAIM: 0.80,
    Kind.ACCEPTANCE_CRITERION: 0.80,
    Kind.TASK_GOAL: 0.80,
    Kind.OWNER_WORDS: 0.83,
    Kind.FINDING_RATIONALE: 0.80,
    Kind.BACKLOG_TRIAGE: 0.80,
    Kind.TICKET_START: 0.87,
    Kind.REPEAT_WORK_DELIVERED: 0.80,
    Kind.EVAL_CRITERION: 0.80,
    Kind.CRITIC_ITEM: 0.80,
    Kind.CARD_PRECEDENT: 0.95,
    Kind.EXECUTION_TIER: 0.80,
    Kind.SHELL_PERMISSION: 0.80,
    Kind.SECOND_OPINION: None,
}
_TOO_DEEP_ANSWER = '{"choices": ' + "[" * 100_000 + "]" * 100_000 + "}"
STATE = "Card question: the nightly job failed twice. Owner's reply: leave it for now"


class _LanguageModel:
    def __init__(self, answer: str | None = "2", failure: Exception | None = None) -> None:
        self.answer, self.failure = answer, failure
        self.prompts: list[str] = []

    def __call__(self, prompt: str, spec: OneShotSpec) -> str | None:
        self.prompts.append(prompt)
        if self.failure is not None:
            raise self.failure
        return self.answer


def _question(kind: Kind = Kind.OPTION, writer: Writer = Writer.OWNER) -> Question[int]:
    return Question(
        kind=kind,
        prompt="Which option? Reply: leave it for now",
        spec=OneShotSpec(system_prompt="Answer with the option number.", tier="balanced"),
        read=lambda raw: int(raw or "0"),
        model=ModelView(
            state=STATE,
            instructions="Which option does the owner's reply plainly mean?",
            criteria={"run again": "start the job once more", "keep it off": "leave the job stopped"},
            decided=lambda label: LABELS.index(label) + 1,
            label=lambda choice: LABELS[choice - 1] if choice else UNCLEAR,
            writer=writer,
        ),
    )


class TestTheSettingPicksTheBackend(TestCase):
    @pytest.fixture(autouse=True)
    def _option_decides(self) -> Iterator[None]:
        with trusted(Kind.OPTION):
            yield

    def test_off_or_without_a_url_only_the_language_model_is_asked(self) -> None:
        for mode, url in (("no", URL), ("yes", ""), ("assess", "")):
            with self.subTest(mode=mode, url=url), DecisionModelStub().serving(mode, url=url) as model:
                llm = _LanguageModel("2")

                judgement = judge(_question(), ask=llm)

                assert (judgement.value, judgement.source) == (2, Source.LLM)
                assert model.requests == []
        assert recorded_rows() == []

    def test_yes_lets_a_sure_model_answer_decide_without_the_language_model(self) -> None:
        llm = _LanguageModel("1")
        sure = choosing("2", {"1": 0.02, "2": 0.95, "3": 0.03}, input_tokens=412)

        with DecisionModelStub(sure).serving("yes") as model:
            judgement = judge(_question(), ask=llm)

        assert (judgement.value, judgement.source) == (2, Source.DECISION_MODEL)
        assert judgement.probabilities["keep it off"] == pytest.approx(0.95)
        assert llm.prompts == []
        request = model.requests[0]
        assert (request.method, str(request.url)) == ("POST", URL)
        assert request.headers["Authorization"] == "Bearer placeholder-decision-model-key"
        assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 10.0)
        (row,) = recorded_rows()
        assert (row["used"], row["model_choice"], row["llm_choice"], row["error"]) == ("decision_model", 2, None, "")
        assert (row["model_confidence"], row["input_tokens"], row["cut"]) == (pytest.approx(0.95), 412, False)

    def test_the_request_is_the_state_and_one_choice_question_with_unclear_last(self) -> None:
        question = _question()
        assert question.model is not None

        with DecisionModelStub(choosing("1", {"1": 1.0})).serving("yes") as model:
            judge(question, ask=_LanguageModel("1"))

        assert model.bodies == [
            {
                "model": "clef-2",
                "state": STATE,
                "questions": {
                    "decision": {
                        "type": "choice",
                        "instructions": question.model.instructions,
                        "criteria": {
                            "run again": "start the job once more",
                            "keep it off": "leave the job stopped",
                            UNCLEAR: "None of the other answers plainly fits.",
                        },
                    }
                },
            }
        ]

    def test_a_kind_decides_only_from_its_own_threshold_on_the_chosen_options_probability(self) -> None:
        cases = (
            (None, 0.99, Source.LLM),
            (0.9, 0.95, Source.DECISION_MODEL),
            (0.9, 0.85, Source.LLM),
            (0.8, 0.85, Source.DECISION_MODEL),
        )
        for threshold, probability, source in cases:
            kinds = {**decision.KINDS, Kind.OPTION: KindPolicy(asked=True, threshold=threshold)}
            reply = choosing("2", {"1": 0.05, "2": probability, "3": 0.05}, confidence=0.4)
            with (
                self.subTest(threshold=threshold, probability=probability),
                patch.object(decision, "KINDS", kinds),
                DecisionModelStub(reply).serving("yes"),
            ):
                judgement = judge(_question(), ask=_LanguageModel("1"))

            assert judgement.source == source

    def test_each_kind_decides_from_the_threshold_the_full_benchmark_set_and_never_below_its_floor(self) -> None:
        assert {kind: policy.threshold for kind, policy in KINDS.items()} == THRESHOLDS
        assert [kind for kind, policy in KINDS.items() if policy.decides and policy.threshold < THRESHOLD_FLOOR] == []

    def test_a_state_past_the_window_as_the_backend_counts_it_is_cut_and_recorded(self) -> None:
        plain = _question()
        assert plain.model is not None
        room = StateWindow.room(plain.model.instructions, plain.model.criteria)
        sizes = {
            "short": ("x" * 1_000, False),
            "exactly the room": ("x" * room, False),
            "one byte past the room": ("x" * (room + 1), True),
            "JSON, denser than four characters a token": ("[" + '{"n": 1}, ' * 20_000 + "]", True),
            "accented text, two bytes a character": ("\u00e9" * 100_000, True),
            "past the window": ("x" * (MAX_INPUT_TOKENS * 4 + 10), True),
        }
        for name, (state, cut) in sizes.items():
            asked = replace(plain, model=replace(plain.model, state=state))
            with self.subTest(name), DecisionModelStub(choosing("2", {"2": 0.95})).serving("yes") as model:
                judge(asked, ask=_LanguageModel("1"))

                (body,) = model.bodies
                assert (body["model"], len(body["state"]) < len(state)) == ("clef-2", cut)
                assert backend_tokens(body) <= REQUEST_TOKENS_AT_MOST
                assert recorded_rows()[-1]["cut"] is cut

    def test_a_model_named_in_the_url_path_is_filled_in_and_a_result_envelope_is_read(self) -> None:
        def enveloped(request: httpx2.Request) -> httpx2.Response:
            inner = json.loads(choosing("2", {"2": 0.95})(request).text)
            return answering({"result": inner, "success": True, "errors": []})(request)

        url = f"{URL}/ai/run/{{model}}"
        with DecisionModelStub(enveloped).serving("yes", url=url) as model:
            judgement = judge(_question(), ask=_LanguageModel("1"))

        assert (judgement.value, str(model.requests[0].url)) == (2, f"{URL}/ai/run/clef-2")

    def test_with_only_the_mode_set_the_benchmarked_backend_is_asked_with_its_account_read_beside_the_key(self) -> None:
        shipped = "https://api.cloudflare.com/client/v4/accounts/0123abcd/ai/run/@cf/cloudflare/clef-2"
        for account, sent, cause in (
            ("", [], "no_key"),
            ("0123abcd/../other", [], "key_unreadable"),
            ("0123abcd", [shipped], ""),
        ):
            if account:
                write_pass("decision-model/account-id", account)
            with (
                self.subTest(account=account),
                DecisionModelStub(choosing("2", {"2": 0.95})).serving("yes", url=None) as model,
            ):
                judge(_question(), ask=_LanguageModel("1"))

                assert [str(request.url) for request in model.requests] == sent
                assert recorded_rows()[-1]["error"] == cause

    def test_an_unclear_model_answer_leaves_the_decision_to_the_language_model(self) -> None:
        unclear = choosing("3", {"1": 0.01, "2": 0.01, "3": 0.98})

        with DecisionModelStub(unclear).serving("yes"):
            judgement = judge(_question(), ask=_LanguageModel("1"))

        assert (judgement.value, judgement.source) == (1, Source.LLM)
        (row,) = recorded_rows()
        assert (row["llm_choice"], row["model_choice"], row["error"]) == (1, 0, "")

    def test_a_model_failure_is_an_error_with_its_cause_and_the_language_model_decides(self) -> None:
        failures = (
            ("timeout", raising(httpx2.ReadTimeout("slow"))),
            ("unreachable", raising(httpx2.ConnectError("refused"))),
            ("refused_url", raising(UnicodeError("label empty or too long"))),
            ("http_503", lambda _request: httpx2.Response(503, text="busy")),
            ("unreadable", lambda _request: httpx2.Response(200, text="<html>gateway</html>")),
            ("unreadable", choosing("2", {"2": 5.0})),
            ("unreadable", choosing("2", {"2": float("nan")})),
            ("unreadable", choosing("2", {})),
            ("unreadable", choosing("two", {"2": 0.99})),
            ("outside_options", choosing("4", {"4": 0.99})),
            (
                "unreadable",
                lambda _request: httpx2.Response(
                    200, text=_TOO_DEEP_ANSWER, headers={"Content-Type": "application/json"}
                ),
            ),
            ("failed", raising(RuntimeError("the store is not ready"))),
        )
        for case, (cause, reply) in enumerate(failures):
            with self.subTest(case=case, cause=cause), DecisionModelStub(reply).serving("yes") as model:
                judgement = judge(_question(), ask=_LanguageModel("1"))

                assert (judgement.value, judgement.source) == (1, Source.LLM)
                assert len(model.requests) == 1
                rows = recorded_rows()
                assert len(rows) == case + 1
                row = rows[-1]
                assert (row["error"], row["used"], row["model_choice"], row["llm_choice"]) == (cause, "llm", None, 1)

    def test_only_a_choice_answer_with_its_probabilities_and_usage_can_decide(self) -> None:
        answer = {"type": "choice", "choice": "keep it off", "confidence": 0.95, "probabilities": {"keep it off": 0.95}}
        usage = {"input_tokens": 10, "output_tokens": 1}
        invalid = {
            "no answers": {"usage": usage},
            "another question": {"answers": {"other": answer}, "usage": usage},
            "no usage": {"answers": {"decision": answer}},
            "a confidence that is a flag": {"answers": {"decision": {**answer, "confidence": True}}, "usage": usage},
            "a confidence above one": {"answers": {"decision": {**answer, "confidence": 1.5}}, "usage": usage},
            "a probability in words": {
                "answers": {"decision": {**answer, "probabilities": {"keep it off": "high"}}},
                "usage": usage,
            },
            "a list": [answer],
        }
        for count, (case, payload) in enumerate(invalid.items(), 1):
            with self.subTest(case=case), DecisionModelStub(answering(payload)).serving("yes") as model:
                judgement = judge(_question(), ask=_LanguageModel("1"))

                assert (judgement.value, judgement.source, len(model.requests)) == (1, Source.LLM, 1)
                rows = recorded_rows()
                assert len(rows) == count
                assert (rows[-1]["error"], rows[-1]["model_choice"]) == ("unreadable", None)
        with DecisionModelStub(answering({"answers": {"decision": answer}, "usage": usage}, status=206)).serving("yes"):
            judge(_question(), ask=_LanguageModel("1"))
        assert recorded_rows()[-1]["error"] == "http_206"

    def test_the_key_goes_only_to_a_plain_http_url_without_a_login(self) -> None:
        refused = (
            "ftp://decision-model.example.invalid",
            "file:///run/decision-model",
            "http://someone@decision-model.example.invalid",
            "http://[::1",
            "http://decision-model.example.invalid:99999",
            "http://decision-model.example.invalid:0",
        )
        for url in refused:
            with self.subTest(url=url), DecisionModelStub().serving("yes", url=url) as model:
                judgement = judge(_question(), ask=_LanguageModel("1"))

                assert (judgement.value, judgement.source, model.requests) == (1, Source.LLM, [])
                assert recorded_rows()[-1]["error"] == "refused_url"

    def test_a_redirect_is_an_error_so_the_key_goes_once_and_only_to_the_configured_url(self) -> None:
        def redirecting(_request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(302, headers={"Location": "http://elsewhere.example.invalid/decide"})

        with DecisionModelStub(redirecting).serving("yes") as model:
            judgement = judge(_question(), ask=_LanguageModel("1"))

        assert (judgement.value, judgement.source) == (1, Source.LLM)
        assert [str(request.url) for request in model.requests] == [URL]
        assert [request.headers.get("Authorization") for request in model.requests] == [
            "Bearer placeholder-decision-model-key"
        ]
        assert recorded_rows()[0]["error"] == "http_302"

    def test_a_proxy_named_in_the_environment_is_never_used(self) -> None:
        sure = choosing("2", {"1": 0.005, "2": 0.99, "3": 0.005})
        proxies = dict.fromkeys(
            ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), "invalid://proxy.example.invalid"
        )

        with (
            patch.dict("os.environ", {**proxies, "NO_PROXY": "", "no_proxy": ""}),
            DecisionModelStub(sure).serving("yes") as model,
        ):
            judgement = judge(_question(), ask=_LanguageModel("1"))

        assert (judgement.source, [str(request.url) for request in model.requests]) == (
            Source.DECISION_MODEL,
            [URL],
        )

    def test_a_missing_or_unsendable_key_is_an_error_and_nothing_is_sent(self) -> None:
        for key, cause in (
            ("", "no_key"),
            ("placeholder-clé", "key_unreadable"),
            ("placeholder\x00key", "key_unreadable"),
        ):
            with self.subTest(key=key), DecisionModelStub().serving("yes", key=key) as model:
                judgement = judge(_question(), ask=_LanguageModel("1"))

                assert (judgement.value, model.requests) == (1, [])
                assert recorded_rows()[-1]["error"] == cause

    def test_a_lone_surrogate_in_the_words_still_reaches_the_model_and_the_record(self) -> None:
        sure = choosing("2", {"1": 0.02, "2": 0.95, "3": 0.03})
        plain = _question()
        assert plain.model is not None
        broken = replace(plain, model=replace(plain.model, state=STATE + "\ud800"))

        with DecisionModelStub(sure).serving("yes") as model:
            judgement = judge(broken, ask=_LanguageModel("1"))

        assert (judgement.value, judgement.source) == (2, Source.DECISION_MODEL)
        assert model.bodies[0]["state"] == STATE + "\ufffd"
        assert recorded_rows()[0]["used"] == "decision_model"

    def test_a_kind_the_model_may_not_see_never_reaches_it_even_in_yes(self) -> None:
        for kind in (kind for kind, policy in KINDS.items() if not policy.asked):
            with self.subTest(kind=kind), DecisionModelStub().serving("yes") as model:
                judgement = judge(_question(kind), ask=_LanguageModel("2"))

                assert (judgement.value, model.requests) == (2, [])
        assert recorded_rows() == []

    def test_words_others_wrote_never_leave_even_in_yes_and_the_client_refuses_them(self) -> None:
        with DecisionModelStub().serving("yes") as model:
            judgement = judge(_question(writer=Writer.OTHERS), ask=_LanguageModel("2"))
            refused = ask_model(_question(writer=Writer.OTHERS).model, configured_backend())

        assert (judgement.value, model.requests, recorded_rows()) == (2, [], [])
        assert refused.error == ModelError.WITHHELD

    def test_a_failed_language_model_turn_raises_and_the_model_answer_is_still_recorded(self) -> None:
        unsure = choosing("1", {"1": 0.6, "2": 0.3, "3": 0.1})
        llm = _LanguageModel(failure=OneShotError("TimeoutError", "timeout"))

        with DecisionModelStub(unsure).serving("yes"), pytest.raises(OneShotError):
            judge(_question(), ask=llm)

        (row,) = recorded_rows()
        assert (row["llm_choice"], row["model_choice"]) == (None, 1)
        assert row["model_probability"] == pytest.approx(0.6)


class TestTheLlmIsTheConfiguredHarness(TestCase):
    @pytest.fixture(autouse=True)
    def _llm_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_AGENT_HARNESS", raising=False)
        monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "placeholder-llm-key")
        # The suite refuses real harness resolution; this test fakes the network instead.
        monkeypatch.setattr("teatree.agents.one_shot.resolve_harness", resolve_harness)

    def test_a_reply_the_model_is_unsure_of_goes_to_whatever_harness_the_instance_runs(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        ConfigSetting.objects.set_value("openai_compatible_base_url", "https://llm.example.invalid/v1")
        ConfigSetting.objects.set_value("openai_compatible_model", "vendor/some-model")
        sent: list[httpx2.Request] = []
        unsure = choosing("2", {"1": 0.3, "2": 0.6})

        def network(request: httpx2.Request) -> httpx2.Response:
            if request.url.host != "llm.example.invalid":
                return unsure(request)
            sent.append(request)
            return text_reply("1", cost_usd=0.0)

        with DecisionModelStub(network).serving("yes"):
            judgement = judge(_question())

        assert (judgement.value, judgement.source) == (1, Source.LLM)
        (request,) = sent
        assert request.url.host == "llm.example.invalid"
        assert "Which option? Reply: leave it for now" in request.content.decode()
        assert recorded_rows()[0]["llm_choice"] == 1


class TestAssess(TestCase):
    def test_the_language_model_decides_and_the_pair_is_recorded_without_any_words(self) -> None:
        sure = choosing("1", {"1": 0.97, "2": 0.02, "3": 0.01})

        with DecisionModelStub(sure).serving("assess") as model:
            judgement = judge(_question(), ask=_LanguageModel("2"))

        assert (judgement.value, judgement.source, len(model.requests)) == (2, Source.LLM, 1)
        (row,) = recorded_rows()
        assert (row["used"], row["llm_choice"], row["model_choice"]) == ("llm", 2, 1)
        assert row["model_probability"] == pytest.approx(0.97)
        assert (row["mode"], row["skipped"], row["error"]) == ("assess", False, "")
        assert isinstance(row["llm_ms"], int)
        assert isinstance(row["model_ms"], int)
        written = "".join(path.read_text() for path in observation_directory().glob("decision-*.jsonl"))
        assert "leave it for now" not in written
        assert not any(label in written for label in LABELS)
        instructions = "Which option does the owner's reply plainly mean?"
        plain = json.dumps([STATE, instructions, list(LABELS)], ensure_ascii=False)
        assert row["fingerprint"] != hashlib.sha256(plain.encode()).hexdigest()[:16]

    def test_the_caller_never_waits_for_the_model(self) -> None:
        release, answered = threading.Event(), threading.Event()

        def held(request: httpx2.Request) -> httpx2.Response:
            release.wait(timeout=10)
            answered.set()
            return choosing("1", {"1": 0.9})(request)

        with DecisionModelStub(held).serving("assess"):
            judgement = judge(_question(), ask=_LanguageModel("2"))
            returned_before_the_model_answered = not answered.is_set()
            release.set()

        assert (judgement.value, returned_before_the_model_answered) == (2, True)
        assert recorded_rows()[0]["model_choice"] == 1

    def test_a_failed_llm_turn_raises_and_the_model_is_still_compared(self) -> None:
        llm = _LanguageModel(failure=OneShotError("TimeoutError", "timeout"))

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            with pytest.raises(OneShotError):
                judge(_question(), ask=llm)
            wait_for_comparison()

        assert len(model.requests) == 1
        (row,) = recorded_rows()
        assert (row["llm_choice"], row["model_choice"], row["skipped"]) == (None, 1, False)

    def test_a_comparison_with_no_thread_to_run_on_is_a_counted_skip(self) -> None:
        with (
            DecisionModelStub().serving("assess") as model,
            patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")),
        ):
            judgement = judge(_question(), ask=_LanguageModel("2"))

        assert (judgement.value, model.requests) == (2, [])
        (row,) = recorded_rows()
        assert (row["skipped"], row["llm_choice"], row["model_choice"]) == (True, 2, None)

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            judge(_question(), ask=_LanguageModel("2"))

        assert (len(model.requests), recorded_rows()[-1]["model_choice"]) == (1, 1)

    def test_a_comparison_in_flight_queues_the_next_ones_and_each_is_asked_in_turn(self) -> None:
        release = threading.Event()

        def held(request: httpx2.Request) -> httpx2.Response:
            release.wait(timeout=10)
            return choosing("1", {"1": 0.9})(request)

        with DecisionModelStub(held).serving("assess") as model:
            for _ in range(3):
                judge(_question(), ask=_LanguageModel("2"))
            release.set()

        assert len(model.requests) == 3
        assert [(row["skipped"], row["model_choice"]) for row in recorded_rows()] == [(False, 1)] * 3

    def test_a_full_backlog_drops_its_oldest_comparison_and_records_the_drop(self) -> None:
        asked, release = threading.Event(), threading.Event()

        def held(request: httpx2.Request) -> httpx2.Response:
            asked.set()
            release.wait(timeout=10)
            return choosing("1", {"1": 0.9})(request)

        llm_answers = ["1", *["2"] * decision.COMPARISONS.size, "1"]
        with DecisionModelStub(held).serving("assess") as model:
            judge(_question(), ask=_LanguageModel(llm_answers[0]))
            assert asked.wait(timeout=10)
            for answer in llm_answers[1:]:
                judge(_question(), ask=_LanguageModel(answer))
            release.set()

        rows = recorded_rows()
        assert len(model.requests) == len(llm_answers) - 1
        assert [(row["skipped"], row["llm_choice"]) for row in rows if row["skipped"]] == [(True, 2)]
        assert len(rows) == len(llm_answers)


class TestTheKindTable:
    def test_every_kind_has_a_policy_and_the_model_decides_only_kinds_it_may_see(self) -> None:
        assert set(KINDS) == set(Kind)
        assert all(policy.asked for policy in KINDS.values() if policy.decides)


class TestFactsQuestion:
    VERDICTS = ("WORK", "WAIT_FOR")

    def test_a_verdict_in_the_set_is_returned_with_its_target_reason_and_evidence(self) -> None:
        answer = json.dumps({"verdict": "wait_for", "target": "7", "reason": "same files", "evidence": ["a.py"]})
        llm = _LanguageModel(f"Here it is: {answer}")

        verdict = judge(
            facts_question(
                Kind.TICKET_WANTED, {"ticket": 1}, self.VERDICTS, instructions="decide", writer=Writer.OTHERS
            ),
            ask=llm,
        )

        assert (verdict.value.verdict, verdict.value.target, verdict.value.reason) == ("WAIT_FOR", "7", "same files")
        assert verdict.value.evidence == ("a.py",)
        assert '"ticket": 1' in llm.prompts[0]

    @pytest.mark.parametrize("answer", ['{"verdict": "DELETE"}', None, "I think you should work on it"])
    def test_anything_but_a_verdict_of_the_set_reads_as_unknown_with_its_cause(self, answer: str | None) -> None:
        question = facts_question(Kind.TICKET_WANTED, {}, self.VERDICTS, instructions="decide", writer=Writer.OTHERS)

        verdict = judge(question, ask=_LanguageModel(answer)).value

        assert (verdict.verdict, bool(verdict.error)) == (UNKNOWN, True)

    def test_the_facts_are_bounded(self) -> None:
        llm = _LanguageModel('{"verdict": "WORK"}')

        judge(
            facts_question(
                Kind.TICKET_WANTED, {"body": "x" * 100_000}, self.VERDICTS, instructions="decide", writer=Writer.OTHERS
            ),
            ask=llm,
        )

        assert len(llm.prompts[0]) < 40_000
