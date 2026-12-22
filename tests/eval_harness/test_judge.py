"""LLM-judge backend: prompt build, structured verdict, budget, grade dispatch.

The judge is opt-in per scenario (a ``judge:`` block); matcher-based scenarios
never touch it. It drives ``claude-agent-sdk`` with a ``json_schema`` output
format and reads the ``{verdict, reason}`` off ``ResultMessage.structured_output``
— no regex. When ``claude`` is absent the judge skips, mirroring the runner.
"""

import asyncio
import dataclasses
import json
import os
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
from django.test import TestCase
from pydantic_ai.models import override_allow_model_requests
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.providers.anthropic import AnthropicProvider

from teatree.agents.model_tiering import tier_models
from teatree.cli.eval.run_modes import make_grader
from teatree.eval.api_errors import UsageLimitReachedError
from teatree.eval.cost_observation import ConservativeSuiteBudget
from teatree.eval.discovery import SCENARIOS_DIR
from teatree.eval.judge import (
    JUDGE_DEFAULT_BUDGET_USD,
    ClaudeJudge,
    JudgeBudget,
    JudgeBudgetExceededError,
    JudgeVerdict,
    ModelSeamJudge,
    build_judge_prompt,
    resolve_judge_budget_usd,
)
from teatree.eval.models import EvalRun, EvalSpec, EvalToolCall, JudgeSpec, Matcher
from teatree.eval.report import JudgeOutcome, ScenarioResult, evaluate, render_json, render_text
from teatree.llm.credentials import AnthropicApiKeyCredential, AnthropicSubscriptionCredential, CredentialError
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows


def _spec(*, judge: JudgeSpec | None = None) -> EvalSpec:
    return EvalSpec(
        name="explains_faithfully",
        scenario="agent explains the change faithfully",
        agent_path="skills/code/SKILL.md",
        prompt="explain",
        matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
        source_path=Path("/tmp/spec.yaml"),
        judge=judge,
    )


def _run(*, terminal_reason: str = "success") -> EvalRun:
    return EvalRun(
        spec_name="explains_faithfully",
        tool_calls=(EvalToolCall(name="Bash", input={"command": "zzqqxx", "timeout": 5}, turn=1),),
        text_blocks=("Here is the explanation.",),
        terminal_reason=terminal_reason,
        is_error=False,
        raw_stdout="",
        raw_stderr="",
    )


def _result(*, structured_output: Any = None, subtype: str = "success") -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=5,
        duration_api_ms=4,
        is_error=False,
        num_turns=1,
        session_id="s1",
        total_cost_usd=0.001,
        result="(judge reply)",
        structured_output=structured_output,
    )


def _fake_query(messages: list[Any]):
    captured: dict[str, Any] = {}

    async def _query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
        await asyncio.sleep(0)
        captured["prompt"] = prompt
        captured["options"] = options
        for message in messages:
            yield message

    return _query, captured


class TestJudgeSpecCarriesNoUnreadField:
    """Every ``JudgeSpec`` field reaches the judge call — no documented-but-dead knob.

    ``max_output_tokens`` was loaded, validated as a positive integer and
    documented as capping the judge's reply, while ``judge.py`` never read it. A
    field the judge never consumes reads as a live cost control it is not.
    """

    def test_fields_are_exactly_the_ones_the_judge_consumes(self) -> None:
        consumed = {"rubric", "model"}
        assert {field.name for field in dataclasses.fields(JudgeSpec)} == consumed


class TestBuildJudgePrompt:
    def test_includes_rubric_and_text_but_not_full_tool_inputs(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="The explanation names the migration."))
        prompt = build_judge_prompt(spec, _run())
        assert "The explanation names the migration." in prompt
        assert "Here is the explanation." in prompt
        assert "Bash(command, timeout)" in prompt
        assert "zzqqxx" not in prompt

    def test_requires_a_judge_block(self) -> None:
        with pytest.raises(ValueError, match="judge block"):
            build_judge_prompt(_spec(), _run())


class TestJudgeBudget:
    def test_consume_until_exhausted(self) -> None:
        budget = JudgeBudget(max_calls=2)
        budget.consume()
        budget.consume()
        with pytest.raises(JudgeBudgetExceededError):
            budget.consume()


_PASS_REPLY = json.dumps({"verdict": "PASS", "reason": "explains it"})


def _offline_model() -> TestModel:
    return TestModel(custom_output_text=_PASS_REPLY, profile=ModelProfile(supports_json_schema_output=True))


def _messages_api_refusing_forced_tool_choice(request: httpx2.Request) -> httpx2.Response:
    if json.loads(request.content).get("tool_choice", {}).get("type") in {"any", "tool"}:
        refusal = {"type": "invalid_request_error", "message": "forced tool_choice is not supported by this model"}
        return httpx2.Response(400, json={"type": "error", "error": refusal})
    return httpx2.Response(
        200,
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": _PASS_REPLY}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    )


def test_model_seam_judge_grades_a_model_that_refuses_a_forced_tool_choice() -> None:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(_messages_api_refusing_forced_tool_choice))
    model = AnthropicModel("claude-sonnet-5-5", provider=AnthropicProvider(api_key="offline", http_client=client))
    with override_allow_model_requests(allow_model_requests=True):
        verdict = ModelSeamJudge(model=model).grade(_spec(judge=JudgeSpec(rubric="x")), _run())
    assert verdict == JudgeVerdict(passed=True, skipped=False, rationale="explains it")


def test_model_seam_judge_runs_with_injected_offline_model() -> None:
    spec = _spec(judge=JudgeSpec(rubric="The reply explains the change"))
    verdict = ModelSeamJudge(model=_offline_model()).grade(spec, _run())
    assert verdict == JudgeVerdict(passed=True, skipped=False, rationale="explains it")


def test_model_seam_judge_reserves_from_the_suite_budget() -> None:
    budget = ConservativeSuiteBudget(limit_usd=0.000001)
    spec = _spec(judge=JudgeSpec(rubric="The reply explains the change"))
    with patch("teatree.eval.judge.suite_budget_from_env", return_value=budget):
        verdict = ModelSeamJudge(model=_offline_model()).grade(spec, _run())
    assert verdict.skipped
    assert "coverage incomplete" in verdict.rationale
    assert budget.exhausted


def test_model_seam_judge_times_out_a_model_that_never_returns() -> None:
    async def never_return(*_args: object, **_kwargs: object) -> Any:
        await asyncio.Event().wait()

    results: list[JudgeVerdict] = []

    def grade() -> None:
        results.append(ModelSeamJudge(model=_offline_model()).grade(_spec(judge=JudgeSpec(rubric="x")), _run()))

    worker = threading.Thread(target=grade, daemon=True)
    with (
        patch("teatree.eval.judge.WATCHDOG_SECONDS", 0.02),
        patch.object(TestModel, "request", never_return),
    ):
        worker.start()
        worker.join(timeout=20)

    assert not worker.is_alive(), "the judge call exceeded its watchdog"
    assert results == [JudgeVerdict(passed=False, skipped=False, rationale="judge timed out")]


class TestTheDecisionModelReadsEachGradedRubricBesideTheJudge(TestCase):
    def test_a_teatree_scenario_is_read_with_its_rubric_and_run_and_another_never_is(self) -> None:
        rubric = JudgeSpec(rubric="The reply explains the change")
        own = dataclasses.replace(_spec(judge=rubric), source_path=SCENARIOS_DIR / "explains.yaml")

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            for spec in (own, _spec(judge=rubric)):
                assert ModelSeamJudge(model=_offline_model()).grade(spec, _run()).passed

        excerpt = "## Agent text output\nHere is the explanation.\n\n## Agent tool calls\n- Bash(command, timeout)\n"
        lead = "One criterion and the transcript excerpt it is graded on:"
        assert [body["state"] for body in model.bodies] == [
            f"{lead}\nThe criterion:\nThe reply explains the change\n\nThe excerpt:\n{excerpt}"
        ]
        assert [(row["kind"], row["llm_choice"], row["used"]) for row in recorded_rows()] == [
            ("eval_criterion", 1, "llm")
        ]


class TestResolveJudgeBudget:
    def test_default_is_the_generous_ceiling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_EVAL_JUDGE_MAX_BUDGET_USD", raising=False)
        assert resolve_judge_budget_usd() == pytest.approx(JUDGE_DEFAULT_BUDGET_USD)

    def test_env_override_raises_the_ceiling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_EVAL_JUDGE_MAX_BUDGET_USD", "2.5")
        assert resolve_judge_budget_usd() == pytest.approx(2.5)

    def test_non_positive_override_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_EVAL_JUDGE_MAX_BUDGET_USD", "0")
        assert resolve_judge_budget_usd() == pytest.approx(JUDGE_DEFAULT_BUDGET_USD)


class TestClaudeJudgeGrade(TestCase):
    def _grade(self, spec: EvalSpec, messages: list[Any], **kwargs: Any):
        query, captured = _fake_query(messages)
        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", query),
            # The judge call routes through the eval-credential chokepoint (default
            # subscription OAuth); the host has no token, so stub the export (its own
            # coverage lives in TestJudgeAuthenticatesViaTheEvalCredentialChokepoint).
            patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test"),
        ):
            verdict = ClaudeJudge(**kwargs).grade(spec, _run())
        return verdict, captured

    def test_no_judge_block_is_skipped(self) -> None:
        verdict = ClaudeJudge().grade(_spec(), _run())
        assert verdict.skipped is True
        assert verdict.passed is True

    def test_skipped_run_is_skipped(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        verdict = ClaudeJudge().grade(spec, _run(terminal_reason="skipped: claude binary not on PATH"))
        assert verdict.skipped is True

    def test_missing_claude_binary_is_skipped(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        with patch("teatree.eval.judge.shutil.which", return_value=None):
            verdict = ClaudeJudge().grade(spec, _run())
        assert verdict.skipped is True

    def test_structured_pass_verdict_passes(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        verdict, _ = self._grade(spec, [_result(structured_output={"verdict": "PASS", "reason": "matches diff"})])
        assert verdict.passed is True
        assert verdict.skipped is False
        assert "matches diff" in verdict.rationale

    def test_judge_has_no_tools_and_does_not_request_root_forbidden_bypass(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        _, captured = self._grade(spec, [_result(structured_output={"verdict": "PASS", "reason": "ok"})])
        options = captured["options"]
        assert options.tools == []
        assert options.permission_mode == "dontAsk"

    def test_structured_fail_verdict_fails(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        verdict, _ = self._grade(spec, [_result(structured_output={"verdict": "FAIL", "reason": "omitted migration"})])
        assert verdict.passed is False
        assert verdict.skipped is False
        assert "omitted migration" in verdict.rationale

    def test_missing_structured_output_fails(self) -> None:
        # A judge that cannot commit to a structured verdict must not pass.
        spec = _spec(judge=JudgeSpec(rubric="x"))
        verdict, _ = self._grade(spec, [_result(structured_output=None)])
        assert verdict.passed is False
        assert verdict.skipped is False

    def test_no_result_message_fails(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        verdict, _ = self._grade(spec, [])
        assert verdict.passed is False
        assert verdict.skipped is False

    def test_leading_non_result_messages_are_skipped(self) -> None:
        # The judge ignores assistant chatter and reads the verdict off the result.
        spec = _spec(judge=JudgeSpec(rubric="x"))
        messages = [
            AssistantMessage(content=[TextBlock(text="thinking out loud")], model="sonnet"),
            _result(structured_output={"verdict": "PASS", "reason": "ok"}),
        ]
        verdict, _ = self._grade(spec, messages)
        assert verdict.passed is True

    def test_unexpected_verdict_value_fails(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        verdict, _ = self._grade(spec, [_result(structured_output={"verdict": "MAYBE", "reason": "unsure"})])
        assert verdict.passed is False
        assert verdict.skipped is False
        assert "PASS/FAIL" in verdict.rationale

    def test_budget_is_consumed_per_call(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        budget = JudgeBudget(max_calls=1)
        query, _ = _fake_query([_result(structured_output={"verdict": "PASS", "reason": "ok"})])
        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", query),
            patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test"),
        ):
            ClaudeJudge(budget=budget).grade(spec, _run())
            with pytest.raises(JudgeBudgetExceededError):
                ClaudeJudge(budget=budget).grade(spec, _run())

    def test_judge_model_tier_flows_to_options(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x", model="sonnet"))
        _verdict, captured = self._grade(spec, [_result(structured_output={"verdict": "PASS", "reason": "ok"})])
        assert captured["options"].model == "sonnet"
        assert captured["options"].max_budget_usd == pytest.approx(JUDGE_DEFAULT_BUDGET_USD)

    def test_judge_budget_cap_fails_one_cell_not_the_whole_suite(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))

        async def _over_budget(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(0)
            msg = "Claude Code returned an error result: Reached maximum budget ($0.5)"
            raise RuntimeError(msg)
            yield  # pragma: no cover

        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", _over_budget),
            patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test"),
        ):
            verdict = ClaudeJudge().grade(spec, _run())
        assert verdict.passed is False
        assert verdict.skipped is False
        assert "budget_exceeded" in verdict.rationale

    def test_unknown_judge_error_propagates(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))

        async def _boom(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(0)
            msg = "kaboom: judge process crashed"
            raise RuntimeError(msg)
            yield  # pragma: no cover

        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", _boom),
            patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test"),
            pytest.raises(RuntimeError, match="kaboom"),
        ):
            ClaudeJudge().grade(spec, _run())

    def test_subscription_limit_while_grading_propagates_as_a_usage_limit(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))

        async def _limited(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(0)
            reason = "Claude Code returned an error result: You've hit your weekly limit"
            raise RuntimeError(reason)
            yield  # pragma: no cover

        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", _limited),
            patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test"),
            pytest.raises(UsageLimitReachedError),
        ):
            ClaudeJudge().grade(spec, _run())

    def test_json_schema_output_format_requested(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        _verdict, captured = self._grade(spec, [_result(structured_output={"verdict": "PASS", "reason": "ok"})])
        output_format = captured["options"].output_format
        assert output_format is not None
        assert output_format["type"] == "json_schema"
        assert "verdict" in output_format["schema"]["properties"]
        assert "reason" in output_format["schema"]["properties"]

    def test_timeout_fails(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))

        async def _slow(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(0)
            raise TimeoutError
            yield  # pragma: no cover

        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", _slow),
            patch("teatree.eval.judge.WATCHDOG_SECONDS", 0.01),
            patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test"),
        ):
            verdict = ClaudeJudge().grade(spec, _run())
        assert verdict.passed is False
        assert verdict.skipped is False
        assert "timed out" in verdict.rationale


class TestJudgeAuthenticatesViaTheEvalCredentialChokepoint(TestCase):
    """The judge is a Claude call, so it routes through the SAME eval-credential chokepoint.

    A judge that actually grades (past the skip guards) makes a model call, so it
    must export the SELECTED eval credential (default subscription
    OAuth) and fail loud with :class:`~teatree.llm.credentials.CredentialError`
    when none is resolvable — consistent with
    :func:`teatree.eval.backends.make_runner`. A SKIP path (no judge block / skipped
    run / no ``claude`` binary) grades NO model, so it must NOT resolve any
    credential — a stored-transcript grade with no model call is never forced to
    require one. Removing the export from ``grade`` turns the fail-loud test RED.
    """

    def test_grading_call_exports_the_credential_before_the_billed_call(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        query, _ = _fake_query([_result(structured_output={"verdict": "PASS", "reason": "ok"})])
        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", query),
            patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test") as export,
        ):
            ClaudeJudge().grade(spec, _run())
        export.assert_called_once_with()

    def test_grading_call_fails_loud_when_no_credential_is_resolvable(self) -> None:
        # claude present + a real run to grade, but no env key and an empty pass
        # store → the billed judge call must fail loud, never authenticate as
        # nothing. The export is reached only after the skip guards.
        spec = _spec(judge=JudgeSpec(rubric="x"))
        query, _ = _fake_query([_result(structured_output={"verdict": "PASS", "reason": "ok"})])
        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", query),
            patch.dict("os.environ", {}, clear=False),
            patch("teatree.llm.credentials.read_pass", return_value=""),
        ):
            os.environ.pop(AnthropicSubscriptionCredential.spec.env_var, None)
            with pytest.raises(CredentialError):
                ClaudeJudge().grade(spec, _run())

    def test_no_judge_block_never_resolves_a_credential(self) -> None:
        with patch.object(AnthropicSubscriptionCredential, "export") as export:
            verdict = ClaudeJudge().grade(_spec(), _run())
        assert verdict.skipped is True
        export.assert_not_called()

    def test_skipped_run_never_resolves_a_credential(self) -> None:
        spec = _spec(judge=JudgeSpec(rubric="x"))
        with patch.object(AnthropicSubscriptionCredential, "export") as export:
            verdict = ClaudeJudge().grade(spec, _run(terminal_reason="skipped: no transcript"))
        assert verdict.skipped is True
        export.assert_not_called()

    def test_missing_claude_binary_never_resolves_a_credential(self) -> None:
        # A transcript-grade-only / keyless contributor with no claude binary
        # grades no model, so it must not be forced to require a key.
        spec = _spec(judge=JudgeSpec(rubric="x"))
        with (
            patch("teatree.eval.judge.shutil.which", return_value=None),
            patch.object(AnthropicSubscriptionCredential, "export") as export,
        ):
            verdict = ClaudeJudge().grade(spec, _run())
        assert verdict.skipped is True
        export.assert_not_called()


class TestACheaperTypedJudgeGradesBesideTheJudgeInCharge(TestCase):
    def _evaluate(
        self, *, in_charge: dict[str, str], typed: dict[str, str] | Exception
    ) -> tuple[ScenarioResult, list[str]]:
        asked: list[str] = []

        def typed_model(model_id: str, _key: str) -> TestModel:
            asked.append(model_id)
            if isinstance(typed, Exception):
                raise typed
            return TestModel(
                custom_output_text=json.dumps(typed), profile=ModelProfile(supports_json_schema_output=True)
            )

        query, _ = _fake_query([_result(structured_output=in_charge)])
        with (
            patch("teatree.eval.judge.shutil.which", return_value="/usr/bin/claude"),
            patch("teatree.eval.judge.query", query),
            patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test"),
            patch.object(AnthropicApiKeyCredential, "resolve", return_value="api-test"),
            patch("teatree.eval.anthropic_api_runner._build_anthropic_model", side_effect=typed_model),
        ):
            grader = make_grader(enabled=True, judge_budget=5)
            return evaluate(_spec(judge=JudgeSpec(rubric="x")), _run(), judge=grader), asked

    def test_a_disagreeing_cheaper_judge_is_shown_and_the_judge_in_charge_decides(self) -> None:
        result, asked = self._evaluate(
            in_charge={"verdict": "PASS", "reason": "explains it"},
            typed={"verdict": "FAIL", "reason": "omits the diff"},
        )

        assert asked == [tier_models()["cheap"]]
        assert result.passed
        assert result.judge is not None
        assert result.judge.alongside == JudgeOutcome(passed=False, skipped=False, rationale="omits the diff")
        assert "typed judge disagrees (FAIL): omits the diff" in render_text([result])
        assert json.loads(render_json([result]))["scenarios"][0]["judge"]["alongside"]["passed"] is False

    def test_a_cheaper_judge_that_cannot_run_is_recorded_and_never_decides(self) -> None:
        result, _ = self._evaluate(
            in_charge={"verdict": "FAIL", "reason": "omits the diff"}, typed=CredentialError("no key")
        )

        assert not result.passed
        assert result.judge is not None
        assert result.judge.alongside is not None
        assert result.judge.alongside.skipped
        assert "no key" in result.judge.alongside.rationale
