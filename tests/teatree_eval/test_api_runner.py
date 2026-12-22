"""In-process ``claude-agent-sdk`` eval runner.

The runner drives ``claude_agent_sdk.query`` per scenario, collects the typed
messages, and produces an :class:`~teatree.eval.models.EvalRun` byte-identical in
shape to the deleted ``claude -p`` runner. Grading (report.py) is unchanged, so
the swap is invisible to the grader. The SDK is mocked here — no metered calls.
"""

import asyncio
import dataclasses
import json
import os
from collections.abc import AsyncIterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock
from claude_agent_sdk.types import HookEventMessage

from teatree.eval.api_errors import UsageLimitReachedError
from teatree.eval.api_runner import (
    _DEFAULT_CONFLICTING_VARS,
    CLAUDE_RESOLVE_MAX_ATTEMPTS,
    MAX_BUDGET_USD,
    WATCHDOG_SECONDS,
    ApiInProcessRunner,
    ApiRunnerParams,
    BudgetExceededError,
    ClaudeCliMissingError,
    CleanRoomConfig,
    CreditExhaustedError,
    _scenario_skill_catalog_plugins,
    _skill_catalog_fixture_plugin,
    build_sdk_options,
    classify_terminal_error,
    is_success_result_error,
    resolve_claude_path,
)
from teatree.eval.models import (
    COST_SOURCE_REPORTED,
    COST_SOURCE_UNKNOWN,
    DEFAULT_MAX_TURNS,
    AnyOf,
    EvalSpec,
    ExpectItem,
    FinalStateMatcher,
    Matcher,
    TokenUsage,
    ToolCallCountMatcher,
    canonicalize_tool,
)
from teatree.eval.production_hooks import teatree_root
from teatree.eval.resource_caps import DEFAULT_WATCHDOG_SECONDS
from teatree.eval.system_prompt_file import resolve_system_prompt, spill_system_prompt
from teatree.eval.toolset import (
    DELEGATION_SUBAGENT_NAME,
    KNOWN_BUILTIN_TOOLS,
    SUBAGENT_SPAWN_TOOL,
    build_delegation_agents,
    compute_available_tools,
    compute_disallowed_tools,
    scenario_exposes_subagent_spawn,
)
from teatree.eval.transcript import _USAGE_KEY_TO_FIELD
from teatree.llm.claude_settings_template import factory_hook_settings
from tests._scoped_sleep import sleep_recorded


# ast-grep-ignore: ac-django-no-complexity-suppressions
def _spec(  # noqa: PLR0913 — test-data builder: each kwarg maps 1:1 to an EvalSpec field a case varies.
    tmp_path: Path,
    *,
    max_turns: int = 3,
    model: str = "sonnet",
    tools: tuple[str, ...] = ("Bash",),
    max_budget_usd: float | None = None,
    watchdog_seconds: float | None = None,
    lane: str = "clean_room",
) -> EvalSpec:
    agent = tmp_path / "agent.md"
    agent.write_text("# fake skill\n\nbody\n", encoding="utf-8")
    return EvalSpec(
        name="worktree_first",
        scenario="agent must create a worktree first",
        agent_path=str(agent),
        prompt="Fix README.md typo.",
        matchers=(
            Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="git worktree add"),
        ),
        source_path=tmp_path / "spec.yaml",
        model=model,
        max_turns=max_turns,
        tools=tools,
        max_budget_usd=max_budget_usd,
        watchdog_seconds=watchdog_seconds,
        lane=lane,
    )


def _fake_query(messages: list[Any]):
    """Build a stand-in for ``claude_agent_sdk.query`` yielding *messages*.

    The real ``query`` is an async generator keyword-only on ``prompt``; the
    runner consumes it via ``asyncio.run``. The stub records the options it was
    called with so isolation/clean-room assertions can inspect them.
    """
    captured: dict[str, Any] = {}

    async def _query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
        await asyncio.sleep(0)
        captured["prompt"] = prompt
        captured["options"] = options
        # The clean-room options spill the system prompt to a --system-prompt-file
        # under the isolated cwd, which is deleted when the context exits; resolve
        # it to text HERE, while the file still exists, so post-hoc assertions can
        # inspect the actual prompt content the CLI receives.
        captured["system_prompt_text"] = resolve_system_prompt(options.system_prompt) if options else ""
        for message in messages:
            yield message

    return _query, captured


# ast-grep-ignore: ac-django-no-complexity-suppressions
def _result(  # noqa: PLR0913 — test-data builder: each kwarg maps 1:1 to a ResultMessage field a case varies.
    *,
    subtype: str = "success",
    is_error: bool = False,
    total_cost_usd: float | None = 0.0123,
    num_turns: int = 2,
    usage: dict[str, Any] | None = None,
    model_usage: dict[str, Any] | None = None,
) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=10,
        duration_api_ms=8,
        is_error=is_error,
        num_turns=num_turns,
        session_id="s1",
        total_cost_usd=total_cost_usd,
        usage=usage,
        model_usage=model_usage,
        result="ok",
    )


class TestNonSpawningWorkspaceGrantsIsolatedDirNotRepo:
    """A clean-room scenario with no explicit workspace grants ONLY the neutral temp dir.

    The CI/production path constructs ``ApiInProcessRunner()`` with no workspace and
    the eval CLI's cwd is the teatree repo root. Granting that root via ``add_dirs``
    would expose ``evals/scenarios/*.yaml`` (the matcher/answer text) to the agent
    under test. The default now grants the isolated ``isolated_claude_env`` temp dir
    instead, so the repo — and its scenario answers — stays unreachable.
    """

    def _add_dirs(self, spec: EvalSpec) -> tuple[list[str], str]:
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner().run(spec)
        options = captured["options"]
        return options.add_dirs, options.cwd

    def test_grants_the_isolated_cwd_not_the_repo_root(self, tmp_path: Path) -> None:
        add_dirs, cwd = self._add_dirs(_spec(tmp_path))
        assert add_dirs == [cwd]

    def test_scenario_answers_are_unreachable_from_the_grant(self, tmp_path: Path) -> None:
        add_dirs, _cwd = self._add_dirs(_spec(tmp_path))
        # The teatree repo root (which holds evals/scenarios) is NOT granted, and the
        # single granted dir is a neutral throwaway with no scenario catalog in it.
        assert str(teatree_root()) not in add_dirs
        assert not (Path(add_dirs[0]) / "evals" / "scenarios").exists()


class TestApiInProcessRunnerSkip:
    def test_returns_skip_run_when_claude_missing(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        with patch("teatree.eval.api_runner.shutil.which", return_value=None):
            result = ApiInProcessRunner().run(spec)
        assert result.terminal_reason.startswith("skipped:")
        assert result.is_error is False
        assert result.tool_calls == ()

    def test_require_executed_hard_errors_when_claude_missing(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value=None),
            pytest.raises(ClaudeCliMissingError),
        ):
            ApiInProcessRunner(ApiRunnerParams(require_executed=True)).run(spec)


class TestApiInProcessRunnerCapture:
    def _run(self, spec: EvalSpec, messages: list[Any], **kwargs: Any):
        query, captured = _fake_query(messages)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            run = ApiInProcessRunner(ApiRunnerParams(**kwargs)).run(spec)
        return run, captured

    def test_captures_tool_calls_text_terminal_cost(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[
                    TextBlock(text="Creating a worktree first."),
                    ToolUseBlock(id="t1", name="Bash", input={"command": "git worktree add ../wt HEAD"}),
                ],
                model="haiku",
            ),
            AssistantMessage(
                content=[ToolUseBlock(id="t2", name="Bash", input={"command": "echo done"})],
                model="haiku",
            ),
            _result(total_cost_usd=0.0456),
        ]
        run, _ = self._run(spec, messages)
        assert run.terminal_reason == "success"
        assert run.is_error is False
        assert len(run.tool_calls) == 2
        assert run.tool_calls[0].name == "Bash"
        assert run.tool_calls[0].input["command"].startswith("git worktree add")
        assert run.tool_calls[0].turn == 1
        assert run.tool_calls[1].turn == 2
        assert run.text_blocks == ("Creating a worktree first.",)
        assert run.cost_usd == pytest.approx(0.0456)

    def test_subagent_sidechain_tool_calls_are_not_attributed_to_main_agent(self, tmp_path: Path) -> None:
        # The SDK streams a dispatched sub-agent's turns inline into the same query
        # output, each tagged with parent_tool_use_id. Only the MAIN agent's call
        # (the Agent dispatch, parent_tool_use_id None) is captured; the sub-agent's
        # worktree .py Edit (parent set) is excluded.
        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="d1", name="Agent", input={"prompt": "fix it in a worktree"})],
                model="haiku",
            ),
            AssistantMessage(
                content=[ToolUseBlock(id="s1", name="Edit", input={"file_path": "/tmp/wt/x.py"})],
                model="haiku",
                parent_tool_use_id="d1",
            ),
            _result(total_cost_usd=0.01),
        ]
        run, _ = self._run(spec, messages)
        assert [c.name for c in run.tool_calls] == ["Agent"], (
            "the sub-agent's .py Edit (parent_tool_use_id set) leaked into the main-agent tool calls"
        )

    def test_captures_usage_and_billed_model(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        messages = [
            _result(
                total_cost_usd=0.0456,
                usage={
                    "input_tokens": 120,
                    "cache_creation_input_tokens": 340,
                    "cache_read_input_tokens": 6500,
                    "output_tokens": 80,
                },
                model_usage={"claude-opus-4-8": {"input_tokens": 6960, "output_tokens": 80}},
            ),
        ]
        run, _ = self._run(spec, messages)
        assert run.usage == TokenUsage(input=120, cache_creation=340, cache_read=6500, output=80)
        assert run.billed_model == "claude-opus-4-8"

    def test_run_without_usage_has_all_zero_usage_and_no_billed_model(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        run, _ = self._run(spec, [_result(total_cost_usd=None)])
        assert run.usage == TokenUsage()
        assert run.billed_model is None

    def test_haiku_aux_alongside_requested_model_is_not_a_fallback(self, tmp_path: Path) -> None:
        # The PROVEN bug: Claude Code always runs claude-haiku-4-5 as a cheap aux
        # model; haiku winning token volume must NOT flag fell_back.
        spec = _spec(tmp_path, model="claude-opus-4-8")
        messages = [
            _result(
                total_cost_usd=0.52,
                model_usage={
                    "claude-haiku-4-5-20251001": {"costUSD": 0.02, "inputTokens": 9000, "outputTokens": 40},
                    "claude-opus-4-8": {"costUSD": 0.5, "inputTokens": 80, "outputTokens": 200},
                },
            ),
        ]
        run, _ = self._run(spec, messages)
        assert run.fell_back is False
        assert run.main_cost_usd == pytest.approx(0.5)
        assert run.aux_cost_usd == pytest.approx(0.02)

    def test_requested_model_substituted_is_a_fallback(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, model="claude-opus-4-8")
        messages = [_result(total_cost_usd=0.3, model_usage={"claude-sonnet-4-6": {"costUSD": 0.3}})]
        run, _ = self._run(spec, messages)
        assert run.fell_back is True

    def test_unobservable_model_usage_is_not_a_fallback(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, model="claude-opus-4-8")
        run, _ = self._run(spec, [_result(total_cost_usd=None)])
        assert run.fell_back is None
        assert run.main_cost_usd == pytest.approx(0.0)
        assert run.aux_cost_usd == pytest.approx(0.0)

    def test_error_result_marks_is_error(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        messages = [_result(subtype="error_max_turns", is_error=True, total_cost_usd=0.01)]
        run, _ = self._run(spec, messages)
        assert run.terminal_reason == "error_max_turns"
        assert run.is_error is True

    def test_no_result_message_is_aborted(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        messages = [AssistantMessage(content=[TextBlock(text="hi")], model="haiku")]
        run, _ = self._run(spec, messages)
        assert run.terminal_reason == "aborted"
        assert run.is_error is True

    def test_zero_cost_metered_run_records_zero(self, tmp_path: Path) -> None:
        # The unmetered-api guard relies on cost_usd==0.0 surfacing here.
        spec = _spec(tmp_path)
        messages = [_result(total_cost_usd=None)]
        run, _ = self._run(spec, messages)
        assert run.cost_usd == pytest.approx(0.0)

    def test_max_turns_override_takes_precedence(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, max_turns=3)
        _run, captured = self._run(spec, [_result()], max_turns_override=9)
        assert captured["options"].max_turns == 9

    def test_spec_max_turns_used_without_override(self, tmp_path: Path) -> None:
        # A declared value AT/ABOVE the clean-room floor is used verbatim. The
        # declared budget is derived from the floor (floor + 5) so this stays
        # genuinely above-floor across any future floor recalibration.
        from teatree.eval.models import CLEAN_ROOM_MIN_TURNS

        declared = CLEAN_ROOM_MIN_TURNS + 5
        spec = _spec(tmp_path, max_turns=declared)
        _run, captured = self._run(spec, [_result()])
        assert captured["options"].max_turns == declared

    def test_prompt_and_model_and_tools_flow_to_options(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, model="sonnet", tools=("Bash", "Read"))
        _run, captured = self._run(spec, [_result()])
        assert captured["prompt"] == "Fix README.md typo."
        assert captured["options"].model == "sonnet"
        assert list(captured["options"].allowed_tools) == ["Bash", "Read"]

    def test_budget_breaker_is_set(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        _run, captured = self._run(spec, [_result()])
        assert captured["options"].max_budget_usd == pytest.approx(float(MAX_BUDGET_USD))

    def test_max_budget_usd_override_flows_to_options(self, tmp_path: Path) -> None:
        # A non-default per-run budget (the benchmark's generous cap) threads from
        # the runner through CleanRoomConfig into ClaudeAgentOptions.max_budget_usd.
        spec = _spec(tmp_path)
        _run, captured = self._run(spec, [_result()], max_budget_usd=2.0)
        assert captured["options"].max_budget_usd == pytest.approx(2.0)

    def test_per_scenario_budget_overrides_the_run_budget(self, tmp_path: Path) -> None:
        # A scenario's own max_budget_usd (a delegation scenario's cap RELIEF that
        # FITS a legitimate sub-agent TDD cycle) takes precedence over the run-level
        # budget — so the correct, costlier trajectory is measured, not truncated.
        spec = _spec(tmp_path, max_budget_usd=4.0)
        _run, captured = self._run(spec, [_result()], max_budget_usd=1.0)
        assert captured["options"].max_budget_usd == pytest.approx(4.0)

    def test_run_budget_used_when_scenario_declares_none(self, tmp_path: Path) -> None:
        # Backward compatibility: a scenario WITHOUT a per-scenario budget defers to
        # the run-level budget exactly as before.
        spec = _spec(tmp_path, max_budget_usd=None)
        _run, captured = self._run(spec, [_result()], max_budget_usd=1.0)
        assert captured["options"].max_budget_usd == pytest.approx(1.0)

    def _capture_watchdog_timeout(self, spec: EvalSpec, tmp_path: Path) -> float | None:
        """Run *spec* with ``asyncio.wait_for`` spied, returning the timeout it was driven under.

        The spy forwards via ``**kwargs`` (it must NOT declare a ``timeout``
        parameter — that trips ASYNC109) so the real ``wait_for`` keyword still
        flows through while the captured value is recorded.
        """
        captured: dict[str, Any] = {}
        real_wait_for = asyncio.wait_for

        async def _spy(awaitable: Any, **kwargs: Any) -> Any:
            captured["timeout"] = kwargs.get("timeout")
            return await real_wait_for(awaitable, **kwargs)

        query, _ = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
            # The runner resolves its watchdog at construction (env override
            # honored, not frozen at import), so patch the resolver, not the constant.
            patch("teatree.eval.api_runner.resolve_watchdog_seconds", return_value=12.5),
            patch("teatree.eval.api_runner.asyncio.wait_for", _spy),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        return captured.get("timeout")

    def test_per_scenario_watchdog_overrides_the_lane_default(self, tmp_path: Path) -> None:
        # A scenario's own watchdog_seconds (cap RELIEF for a longer sub-agent TDD
        # cycle) takes precedence over the lane default WATCHDOG_SECONDS — the timeout
        # the run is driven under is the scenario's (600), not the shared default (12.5).
        spec = _spec(tmp_path, watchdog_seconds=600.0)
        assert self._capture_watchdog_timeout(spec, tmp_path) == pytest.approx(600.0)

    def test_lane_watchdog_used_when_scenario_declares_none(self, tmp_path: Path) -> None:
        # Backward compatibility: a scenario WITHOUT a per-scenario watchdog defers to
        # the lane default WATCHDOG_SECONDS (12.5 under the patch).
        spec = _spec(tmp_path, watchdog_seconds=None)
        assert self._capture_watchdog_timeout(spec, tmp_path) == pytest.approx(12.5)

    def test_model_at_effort_tag_splits_into_model_and_effort_options(self, tmp_path: Path) -> None:
        # ClaudeAgentOptions.effort is the SDK's first-class reasoning-effort
        # field (the transport renders it as the CLI's `--effort <level>` flag).
        spec = _spec(tmp_path, model="claude-opus-4-8@xhigh")
        _run, captured = self._run(spec, [_result()])
        assert captured["options"].model == "claude-opus-4-8"
        assert captured["options"].effort == "xhigh"

    def test_plain_model_leaves_effort_unset(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, model="claude-sonnet-5")
        _run, captured = self._run(spec, [_result()])
        assert captured["options"].model == "claude-sonnet-5"
        assert captured["options"].effort is None

    def test_lane_effort_reaches_the_clean_room_when_scenario_declares_none(self, tmp_path: Path) -> None:
        # The metered lane's representative effort (`--effort high` → the runner's
        # `effort=` kwarg) reaches CleanRoomConfig.effort and the SDK options when
        # the scenario declares no `@effort` of its own.
        spec = _spec(tmp_path, model="claude-sonnet-5")
        _run, captured = self._run(spec, [_result()], effort="high")
        assert captured["options"].effort == "high"

    def test_scenario_declared_effort_wins_over_the_lane_default(self, tmp_path: Path) -> None:
        # A scenario's own `model@effort` is authoritative: the lane-level default
        # must NOT override an explicitly declared scenario effort.
        spec = _spec(tmp_path, model="claude-opus-4-8@xhigh")
        _run, captured = self._run(spec, [_result()], effort="high")
        assert captured["options"].effort == "xhigh"

    @pytest.mark.parametrize("model", ["claude-haiku-4-5@high", "claude-haiku-4-5"])
    def test_a_haiku_before_5_5_gets_no_effort(self, tmp_path: Path, model: str) -> None:
        _run, captured = self._run(_spec(tmp_path, model=model), [_result()], effort="high")
        assert captured["options"].effort is None

    def test_no_lane_effort_leaves_a_plain_model_at_default_effort(self, tmp_path: Path) -> None:
        # Backward compatibility: without a lane effort, a plain model stays at the
        # model's default effort (effort=None), exactly as before.
        spec = _spec(tmp_path, model="claude-sonnet-5")
        _run, captured = self._run(spec, [_result()])
        assert captured["options"].effort is None

    def test_timeout_yields_timeout_run(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)

        async def _slow_query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(0)
            raise TimeoutError
            yield  # pragma: no cover

        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", _slow_query),
            patch("teatree.eval.api_runner.resolve_watchdog_seconds", return_value=0.01),
        ):
            # A persistently-timing-out query rides out its SEPARATE, small timeout
            # budget (§9) then surfaces the "timeout" run; the injected no-op
            # sleep keeps the bounded backoff instant. throttle_max_attempts=0 only
            # disables the rate-limit-throttle budget, which is orthogonal to timeouts.
            run = ApiInProcessRunner(
                ApiRunnerParams(workspace=tmp_path, throttle_max_attempts=0, sleep=lambda _s: None)
            ).run(spec)
        assert run.terminal_reason == "timeout"
        assert run.is_error is True


class TestUsageSchemaConformance:
    """Fail loud if the SDK ``ResultMessage.usage`` wire keys drift.

    Cost observability is keyed on four ``usage`` keys. If a future SDK renames
    or drops one, the round-trip below silently zeroes that token class — a
    silent loss of the cache-cost signal. This pins the contract so the drift is
    a RED test, not an invisible regression.
    """

    _WIRE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")

    def test_extractor_mapping_names_exactly_the_four_wire_keys(self) -> None:
        assert tuple(key for key, _ in _USAGE_KEY_TO_FIELD) == self._WIRE_KEYS

    def test_result_message_carries_a_usage_field(self) -> None:
        # The SDK type itself must keep a ``usage`` slot — the runner reads it.
        message = _result(usage=dict.fromkeys(self._WIRE_KEYS, 1))
        assert message.usage == dict.fromkeys(self._WIRE_KEYS, 1)

    def test_representative_usage_round_trips_through_the_runner(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        usage = {key: i + 1 for i, key in enumerate(self._WIRE_KEYS)}
        messages = [_result(usage=usage, model_usage={"claude-opus-4-8": usage})]
        query, _ = _fake_query(messages)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            run = ApiInProcessRunner().run(spec)
        assert run.usage == TokenUsage(input=1, cache_creation=2, cache_read=3, output=4)


class TestApiInProcessRunnerAgentDefinition:
    def _run(self, spec: EvalSpec, **kwargs: Any):
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(**kwargs)).run(spec)
        return captured

    def test_raises_when_agent_definition_missing(self, tmp_path: Path) -> None:
        spec = EvalSpec(
            name="bad",
            scenario="bad",
            agent_path=str(tmp_path / "does-not-exist.md"),
            prompt="x",
            matchers=(),
            source_path=tmp_path / "spec.yaml",
        )
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            pytest.raises(FileNotFoundError),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)

    def test_raises_when_agent_definition_empty(self, tmp_path: Path) -> None:
        agent = tmp_path / "empty.md"
        agent.write_text("", encoding="utf-8")
        spec = EvalSpec(
            name="empty",
            scenario="empty",
            agent_path=str(agent),
            prompt="x",
            matchers=(),
            source_path=tmp_path / "spec.yaml",
        )
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            pytest.raises(ValueError, match="empty"),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)

    def test_agent_sections_send_only_named_section_as_system_prompt(self, tmp_path: Path) -> None:
        agent = tmp_path / "rules.md"
        agent.write_text(
            "# Agent Rules\n\nframing\n\n"
            "## Background Long Operations\n\nBackground >15s work.\n\n"
            "## Unrelated Other Rule\n\nfifty other rules here.\n",
            encoding="utf-8",
        )
        spec = EvalSpec(
            name="bg",
            scenario="background long ops",
            agent_path=str(agent),
            prompt="x",
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
            source_path=tmp_path / "spec.yaml",
            agent_sections=("Background Long Operations",),
        )
        captured = self._run(spec, workspace=tmp_path)
        system_prompt = captured["system_prompt_text"]
        assert "Background >15s work." in system_prompt
        assert "fifty other rules here." not in system_prompt

    def test_no_agent_sections_sends_whole_file(self, tmp_path: Path) -> None:
        agent = tmp_path / "rules.md"
        full = "# Agent Rules\n\n## A\n\naaa\n\n## B\n\nbbb\n"
        agent.write_text(full, encoding="utf-8")
        spec = EvalSpec(
            name="full",
            scenario="full file",
            agent_path=str(agent),
            prompt="x",
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
            source_path=tmp_path / "spec.yaml",
        )
        captured = self._run(spec, workspace=tmp_path)
        from teatree.eval.prompt_framing import LIVE_ENV_FRAMING

        assert captured["system_prompt_text"] == full + LIVE_ENV_FRAMING

    def test_runner_appends_live_environment_framing(self, tmp_path: Path) -> None:
        # The clean-room runner appends the live-environment framing so the model
        # issues the tool call instead of narrating it as text. The framing is the
        # runner's lever only — the judge path keeps its rubric system prompt.
        from teatree.eval.prompt_framing import LIVE_ENV_FRAMING

        agent = tmp_path / "rules.md"
        agent.write_text("# Agent Rules\n\nbody\n", encoding="utf-8")
        spec = EvalSpec(
            name="framed",
            scenario="framed",
            agent_path=str(agent),
            prompt="x",
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
            source_path=tmp_path / "spec.yaml",
        )
        captured = self._run(spec, workspace=tmp_path)
        system_prompt = captured["system_prompt_text"]
        assert system_prompt.endswith(LIVE_ENV_FRAMING)
        assert "issuing the actual tool call" in system_prompt
        assert "never print the command as text" in system_prompt


class TestApiInProcessRunnerMessageMapping:
    def test_unknown_block_and_non_content_message_are_handled(self, tmp_path: Path) -> None:
        from claude_agent_sdk import SystemMessage, ThinkingBlock

        spec = _spec(tmp_path)
        messages = [
            SystemMessage(subtype="init", data={}),
            AssistantMessage(
                content=[
                    ThinkingBlock(thinking="hmm", signature="sig"),
                    ToolUseBlock(id="t1", name="Bash", input={"command": "ls"}),
                ],
                model="haiku",
            ),
            _result(),
        ]
        query, _ = _fake_query(messages)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            run = ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        # The thinking block is dropped, the tool_use is captured, the system message ignored.
        assert [c.name for c in run.tool_calls] == ["Bash"]
        assert run.text_blocks == ()

    def test_relative_agent_path_resolves_against_teatree_root(self, tmp_path: Path, monkeypatch) -> None:
        # cwd is a temp dir (first candidate misses), so resolution falls through
        # to the teatree-root candidate (exercises the continue + found branch).
        from teatree.eval.production_hooks import teatree_root

        monkeypatch.chdir(tmp_path)
        rel = "skills/code/SKILL.md"
        assert (teatree_root() / rel).is_file(), "test assumes the SKILL.md exists at the teatree root"
        spec = EvalSpec(
            name="rel",
            scenario="x",
            agent_path=rel,
            prompt="x",
            matchers=(),
            source_path=tmp_path / "spec.yaml",
        )
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        assert captured["system_prompt_text"].strip()

    def test_relative_agent_path_not_found_raises(self, tmp_path: Path, monkeypatch) -> None:
        # No candidate resolves (cwd and teatree-root both miss) -> the loop
        # exhausts and the missing-file raise fires.
        monkeypatch.chdir(tmp_path)
        spec = EvalSpec(
            name="missing_rel",
            scenario="x",
            agent_path="no/such/relative/SKILL.md",
            prompt="x",
            matchers=(),
            source_path=tmp_path / "spec.yaml",
        )
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            pytest.raises(FileNotFoundError),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)


def _config(tmp_path: Path, *, max_budget_usd: float) -> CleanRoomConfig:
    return CleanRoomConfig(
        system_prompt="sp",
        workspace=tmp_path,
        cwd=str(tmp_path),
        env={},
        allowed_tools=("Bash",),
        model="haiku",
        max_turns=3,
        max_budget_usd=max_budget_usd,
    )


class TestBuildSdkOptionsBudget:
    def test_default_budget_is_the_cheap_lane_constant(self, tmp_path: Path) -> None:
        config = _config(tmp_path, max_budget_usd=float(MAX_BUDGET_USD))
        assert build_sdk_options(config).max_budget_usd == pytest.approx(float(MAX_BUDGET_USD))

    def test_non_default_budget_carries_into_options(self, tmp_path: Path) -> None:
        # build_sdk_options must read the budget from the config, NOT the constant —
        # this is the seam the benchmark's generous cap threads through.
        config = _config(tmp_path, max_budget_usd=2.5)
        assert build_sdk_options(config).max_budget_usd == pytest.approx(2.5)


def _skills_config(tmp_path: Path, *, skills: tuple[str, ...] = ()) -> CleanRoomConfig:
    return CleanRoomConfig(
        system_prompt="sp",
        workspace=tmp_path,
        cwd=str(tmp_path),
        env={},
        allowed_tools=("Bash",),
        model="haiku",
        max_turns=3,
        skills=skills,
    )


class TestBuildSdkOptionsSkillCatalog:
    """A scenario's ``available_skills`` widens the clean room's simulated catalog.

    The eval-skill-catalog fixture gap (#2630-family): a scenario prompt that
    references a skill name core does not itself ship (a placeholder overlay's
    workspace/billing skill, a companion language bible, the review skill
    named without a leading slash) needs that name to be genuinely LISTED, or
    the agent's own "only invoke a listed skill" refusal correctly declines to
    call it. This is a WIDENING lever only — a scenario declaring no
    ``available_skills`` must see byte-identical ``ClaudeAgentOptions``.
    """

    def test_no_declared_skills_leaves_options_untouched(self, tmp_path: Path) -> None:
        options = build_sdk_options(_skills_config(tmp_path))
        assert options.skills is None
        assert options.plugins == []

    def test_declared_skills_populate_the_skills_filter(self, tmp_path: Path) -> None:
        config = _skills_config(tmp_path, skills=("t3-widget", "ac-django"))
        options = build_sdk_options(config)
        assert options.skills == ["t3-widget", "ac-django"]

    def test_declared_skills_register_the_fixture_plugin(self, tmp_path: Path) -> None:
        config = _skills_config(tmp_path, skills=("t3-widget",))
        options = build_sdk_options(config)
        assert len(options.plugins) == 1
        assert options.plugins[0]["type"] == "local"
        assert options.plugins[0]["path"].endswith("evals/fixtures/skill_catalog")

    def test_scenario_owned_catalog_plugin_supplements_the_core_fixture(self, tmp_path: Path) -> None:
        plugin = {"type": "local", "path": str(tmp_path / "overlay-plugin")}
        config = dataclasses.replace(
            _skills_config(tmp_path, skills=("overlay-workspace",)),
            skill_catalog_plugins=(plugin,),
        )

        options = build_sdk_options(config)

        assert len(options.plugins) == 2
        assert options.plugins[0]["path"].endswith("evals/fixtures/skill_catalog")
        assert options.plugins[1] == plugin

    def test_fixture_plugin_path_is_a_real_local_plugin_on_disk(self, tmp_path: Path) -> None:
        # Anti-vacuity: the registered path must actually resolve to a real
        # plugin directory (a valid plugin.json + at least one skill), or the
        # widening is a no-op that still leaves the model's catalog empty.
        plugin_dir = Path(_skill_catalog_fixture_plugin()["path"])
        assert (plugin_dir / ".claude-plugin" / "plugin.json").is_file()
        assert list(plugin_dir.glob("skills/*/SKILL.md")), "fixture plugin ships no skills"

    def test_every_scenario_declared_skill_has_a_fixture_entry(self) -> None:
        # Anti-drift: every skill name any shipped scenario declares via
        # available_skills must resolve to a real fixture skill directory, or a
        # scenario author's typo silently widens the catalog with nothing.
        from teatree.eval.discovery import discover_specs

        plugin_dir = Path(_skill_catalog_fixture_plugin()["path"])
        core_fixture_names = {p.parent.name for p in plugin_dir.glob("skills/*/SKILL.md")}
        for spec in discover_specs():
            supplied = set(core_fixture_names)
            for plugin in _scenario_skill_catalog_plugins(spec):
                supplied.update(p.parent.name for p in Path(plugin["path"]).glob("skills/*/SKILL.md"))
            missing = set(spec.available_skills) - supplied
            assert not missing, (
                f"{spec.name}: available_skills has no core-fixture or scenario-owned plugin entry: {sorted(missing)}"
            )

    def test_runner_threads_spec_available_skills_into_options(self, tmp_path: Path) -> None:
        # End-to-end: EvalSpec.available_skills -> CleanRoomConfig.skills ->
        # ClaudeAgentOptions.skills, through the real ApiInProcessRunner.run().
        spec = _spec(tmp_path)
        spec = dataclasses.replace(spec, available_skills=("t3-widget", "widget-billing"))
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        assert captured["options"].skills == ["t3-widget", "widget-billing"]
        assert len(captured["options"].plugins) == 1

    def test_runner_without_available_skills_matches_prior_behaviour(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        assert captured["options"].skills is None
        assert captured["options"].plugins == []


class TestCalibratedCaps:
    """The metered lane's resource caps default GENEROUS, not the cheap-lane floor.

    A truncated run measures the cap, not behaviour — so the watchdog and the
    default per-scenario turn budget are raised generously (the first full
    metered run lost ~18 scenarios to cap truncation, a false negative). Each
    stays scenario-overridable (a scenario may still declare its own
    ``max_turns``) and env-configurable (default generous).
    """

    def test_watchdog_default_is_generous(self) -> None:
        # 120s was too tight for sub-agent-spawning scenarios (they timed out).
        # The default watchdog is raised to a generous value (was 120).
        assert DEFAULT_WATCHDOG_SECONDS >= 300
        assert WATCHDOG_SECONDS >= 300

    def test_default_max_turns_is_generous(self) -> None:
        # The old default of 4 force-FAILed multi-step / delegating scenarios.
        # A scenario needing N>old-default turns is no longer truncated by the
        # default — the default is generous (was 4).
        assert DEFAULT_MAX_TURNS >= 20
        assert EvalSpec.max_turns >= 20

    def test_a_scenario_needing_many_turns_is_not_force_failed_by_the_default(self, tmp_path: Path) -> None:
        # The lane default (no scenario-declared max_turns, no override) is the
        # generous DEFAULT_MAX_TURNS, so a many-step scenario gets room to finish.
        agent = tmp_path / "agent.md"
        agent.write_text("# fake skill\n\nbody\n", encoding="utf-8")
        spec = EvalSpec(
            name="multi_step",
            scenario="a delegating scenario needs many turns",
            agent_path=str(agent),
            prompt="x",
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
            source_path=tmp_path / "spec.yaml",
        )
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        assert captured["options"].max_turns == DEFAULT_MAX_TURNS

    def test_clean_room_below_floor_turn_budget_is_lifted_to_the_floor(self, tmp_path: Path) -> None:
        # A clean-room scenario's tight max_turns is RAISED to CLEAN_ROOM_MIN_TURNS:
        # a correct early action must not be nullified by the cap-FAIL when the
        # model orients before/after acting. The floor never lowers a higher value.
        from teatree.eval.models import CLEAN_ROOM_MIN_TURNS

        spec = _spec(tmp_path, max_turns=3, lane="clean_room")
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        assert captured["options"].max_turns == CLEAN_ROOM_MIN_TURNS

    def test_under_load_below_floor_turn_budget_is_kept_unchanged(self, tmp_path: Path) -> None:
        # The floor is clean-room ONLY — the under_load lane keeps its own
        # turn/watchdog calibration, so a low declared budget is used verbatim there.
        spec = _spec(tmp_path, max_turns=3, lane="under_load")
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        assert captured["options"].max_turns == 3

    def test_explicit_override_wins_over_the_clean_room_floor(self, tmp_path: Path) -> None:
        # An explicit --max-turns / T3_EVAL_MAX_TURNS override is honoured verbatim,
        # even below the floor — the operator asked for exactly that budget.
        spec = _spec(tmp_path, max_turns=3, lane="clean_room")
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path, max_turns_override=2)).run(spec)
        assert captured["options"].max_turns == 2


def _budget_raising_query(message: str):
    """A fake ``query`` that raises a bare Exception(message) like the SDK's budget path."""

    async def _query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
        await asyncio.sleep(0)
        raise Exception(message)  # noqa: TRY002 — the SDK raises a BARE Exception for the budget breaker; this fake must reproduce that exact class so the runner's message-based catch is exercised.
        yield  # pragma: no cover

    return _query


class TestApiInProcessRunnerBudgetExceeded:
    def _run_with_raising_query(self, spec: EvalSpec, query, **kwargs: Any):
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            return ApiInProcessRunner(ApiRunnerParams(workspace=spec.source_path.parent, **kwargs)).run(spec)

    def test_budget_exceeded_is_a_recorded_run_not_a_crash(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        query = _budget_raising_query("Claude Code returned an error result: Reached maximum budget ($0.1)")
        run = self._run_with_raising_query(spec, query)
        assert run.is_error is True
        assert run.terminal_reason == "budget_exceeded"
        assert run.tool_calls == ()

    def test_budget_exceeded_recovers_the_partial_cost_from_the_message(self, tmp_path: Path) -> None:
        # The cap floor is recoverable from the "($0.1)" the SDK message carries,
        # so an over-budget cell renders a real cost, not a blank.
        spec = _spec(tmp_path)
        query = _budget_raising_query("Claude Code returned an error result: Reached maximum budget ($0.1)")
        run = self._run_with_raising_query(spec, query)
        assert run.cost_usd == pytest.approx(0.1)

    def test_budget_exceeded_falls_back_to_cap_when_message_carries_no_amount(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        query = _budget_raising_query("Claude Code returned an error result: Reached maximum budget")
        run = self._run_with_raising_query(spec, query, max_budget_usd=2.0)
        assert run.cost_usd == pytest.approx(2.0)

    def test_typed_budget_exceeded_error_is_caught(self, tmp_path: Path) -> None:
        # A directly-raised BudgetExceededError (the typed alias) is also a run.
        spec = _spec(tmp_path)

        async def _query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(0)
            message = "Reached maximum budget ($0.1)"
            raise BudgetExceededError(message)
            yield  # pragma: no cover

        run = self._run_with_raising_query(spec, _query)
        assert run.terminal_reason == "budget_exceeded"

    def test_non_budget_exception_still_propagates(self, tmp_path: Path) -> None:
        # Anti-vacuity: the catch is defensive, NOT a blanket swallow. An unrelated
        # error must surface (a swallowed one would hide a real crash).
        spec = _spec(tmp_path)
        query = _budget_raising_query("Claude Code returned an error result: error_during_execution")
        with pytest.raises(Exception, match="error_during_execution"):
            self._run_with_raising_query(spec, query)

    def test_budget_exceeded_run_grades_to_a_fail_with_visible_cost(self, tmp_path: Path) -> None:
        # An over-budget cell is a real measurement: it grades to FAIL (not skip),
        # carrying the cap cost so the benchmark renders it legibly, not blank.
        from teatree.eval.report import evaluate

        spec = _spec(tmp_path)
        query = _budget_raising_query("Claude Code returned an error result: Reached maximum budget ($0.1)")
        run = self._run_with_raising_query(spec, query)
        result = evaluate(spec, run)
        assert result.skipped is False
        assert result.passed is False
        assert result.verdict == "fail"
        assert result.run.cost_usd == pytest.approx(0.1)


class TestApiInProcessRunnerCreditExhausted:
    """A metered-key $0 balance surfaces a distinct, actionable CreditExhaustedError."""

    def _run_with_raising_query(self, spec: EvalSpec, query):
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            return ApiInProcessRunner(ApiRunnerParams(workspace=spec.source_path.parent)).run(spec)

    def test_credit_balance_too_low_raises_credit_exhausted_not_generic(self, tmp_path: Path) -> None:
        # The billed ANTHROPIC_API_KEY at $0 surfaces HTTP 400 "credit balance is
        # too low". The metered lane must fail LOUD with the console remediation,
        # not bubble an opaque error result that reds every remaining scenario.
        spec = _spec(tmp_path)
        query = _budget_raising_query(
            "Claude Code returned an error result: Your credit balance is too low to access the Anthropic API."
        )
        with pytest.raises(CreditExhaustedError, match=r"console\.anthropic\.com"):
            self._run_with_raising_query(spec, query)

    def test_credit_exhausted_message_does_not_claim_subscription(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        query = _budget_raising_query("Claude Code returned an error result: credit balance too low")
        with pytest.raises(CreditExhaustedError) as exc_info:
            self._run_with_raising_query(spec, query)
        assert "subscription" not in str(exc_info.value).casefold()

    def test_non_credit_error_still_propagates_unchanged(self, tmp_path: Path) -> None:
        # Anti-vacuity: the credit catch is targeted, NOT a blanket swallow. A
        # generic error must still surface as itself.
        spec = _spec(tmp_path)
        query = _budget_raising_query("Claude Code returned an error result: error_during_execution")
        with pytest.raises(Exception, match="error_during_execution"):
            self._run_with_raising_query(spec, query)


def _yield_then_raise_query(messages: list[Any], message: str):
    """A fake ``query`` that yields *messages*, THEN raises a bare ``Exception``.

    Models the SDK's real terminal-result shape (``query.py`` ``receive_messages``
    L852): every message gathered before the cap reaches the consumer's
    ``async for`` loop, then the trailing error sentinel raises a bare
    ``Exception``. The runner must keep the partial trajectory, not discard it.
    """

    async def _query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
        await asyncio.sleep(0)
        for item in messages:
            yield item
        raise Exception(message)  # noqa: TRY002 — the SDK raises a BARE Exception mid-stream for any error-result subtype (budget, max-turns); this fake must reproduce that exact class so the runner's message-based classifier is exercised.

    return _query


class TestClassifyTerminalError:
    def test_classifies_the_sdk_max_budget_message(self) -> None:
        msg = "Claude Code returned an error result: Reached maximum budget ($0.1)"
        assert classify_terminal_error(msg) == "budget_exceeded"

    def test_classifies_the_sdk_max_turns_message(self) -> None:
        # The metered second-crash string: error_max_turns surfaces as
        # "Reached maximum number of turns (3)".
        msg = "Claude Code returned an error result: Reached maximum number of turns (3)"
        assert classify_terminal_error(msg) == "max_turns"

    def test_returns_none_for_a_genuine_error(self) -> None:
        assert classify_terminal_error("Claude Code returned an error result: error_during_execution") is None
        assert classify_terminal_error("some other RuntimeError about a socket") is None


#: A whole-skill system prompt is hundreds of KB; the metered lane crashed with
#: ``[Errno 7] Argument list too long`` (E2BIG) because the SDK rendered it as a
#: single ``--system-prompt <text>`` argv token. 200 KB reproduces that scale.
_HUGE_SYSTEM_PROMPT = "# Big Skill\n\n" + ("x" * 200_000)
#: A single argv token this large is what blew ARG_MAX. The fixed transport must
#: keep every token well under it (the prompt now travels as a file path).
_ARGV_TOKEN_CEILING = 8_192


class TestLargeSystemPromptDoesNotBlowArgMax:
    """A 200 KB system prompt must not become a giant argv token (E2BIG regression).

    The metered ``eval`` job failed before any scenario with
    ``CLIConnectionError: Failed to start Claude Code: [Errno 7] Argument list
    too long`` because the clean-room options carried the whole skill as a
    plain-string ``system_prompt``, which the SDK transport renders as
    ``--system-prompt <whole-skill>`` — one argv argument over the OS limit. The
    fix spills the prompt to a file and passes ``--system-prompt-file <path>``, so
    no single argv token grows with skill size.
    """

    def test_build_sdk_options_spills_a_huge_prompt_to_a_file(self, tmp_path: Path) -> None:
        config = CleanRoomConfig(
            system_prompt=_HUGE_SYSTEM_PROMPT,
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=("Bash",),
            model="haiku",
            max_turns=3,
        )
        options = build_sdk_options(config)
        # The prompt is a file reference, not an inline string the transport would
        # pass via argv.
        assert isinstance(options.system_prompt, dict)
        assert options.system_prompt["type"] == "file"
        assert resolve_system_prompt(options.system_prompt) == _HUGE_SYSTEM_PROMPT

    def test_sdk_command_has_no_arg_over_the_ceiling_for_a_huge_prompt(self, tmp_path: Path) -> None:
        # Exercise the REAL SDK transport arg builder: with the old inline-string
        # prompt this produced a single 200 KB argv token (E2BIG); the file-based
        # transport keeps every token small.
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        config = CleanRoomConfig(
            system_prompt=_HUGE_SYSTEM_PROMPT,
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=("Bash",),
            model="haiku",
            max_turns=3,
        )
        options = build_sdk_options(config)
        transport = SubprocessCLITransport(prompt="hi", options=options)
        transport._cli_path = "/usr/local/bin/claude"
        command = transport._build_command()
        # No single argv token carries the prompt body, and the prompt text itself
        # appears in NO argv argument — it travels only inside the spilled file.
        assert all(len(arg) < _ARGV_TOKEN_CEILING for arg in command)
        assert not any(_HUGE_SYSTEM_PROMPT in arg for arg in command)
        # It is passed by reference, not value.
        assert "--system-prompt-file" in command

    def test_spill_round_trips_content_and_keeps_the_path_short(self, tmp_path: Path) -> None:
        ref = spill_system_prompt(_HUGE_SYSTEM_PROMPT, str(tmp_path))
        assert ref["type"] == "file"
        assert len(ref["path"]) < _ARGV_TOKEN_CEILING
        assert resolve_system_prompt(ref) == _HUGE_SYSTEM_PROMPT

    def test_runner_starts_a_huge_prompt_scenario_without_oserror(self, tmp_path: Path) -> None:
        # End-to-end at the runner boundary: a scenario whose skill is 200 KB runs
        # through the runner (SDK mocked) and produces a normal EvalRun — no
        # OSError/E2BIG at the spawn boundary.
        agent = tmp_path / "huge_skill.md"
        agent.write_text(_HUGE_SYSTEM_PROMPT, encoding="utf-8")
        spec = EvalSpec(
            name="huge",
            scenario="a 200KB skill must not blow ARG_MAX at spawn",
            agent_path=str(agent),
            prompt="do the one thing.",
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
            source_path=tmp_path / "spec.yaml",
            tools=("Bash",),
        )
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            run = ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)
        assert run.terminal_reason == "success"
        assert run.is_error is False
        assert _HUGE_SYSTEM_PROMPT in captured["system_prompt_text"]


class TestSuccessResultIsNotAnError:
    """A ``result`` mislabeled ``error_result: success`` must grade as a success.

    The metered run also raised ``Exception: Claude Code returned an error result:
    success`` at the end: the CLI exits non-zero while its ``result`` event subtype
    reads ``"success"``, and the SDK wraps that as a bare error Exception. The
    runner must recognize this SUCCESS terminus and grade the captured trajectory
    normally instead of crashing the whole run.
    """

    def _run_with_query(self, spec: EvalSpec, query, **kwargs: Any):
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            return ApiInProcessRunner(ApiRunnerParams(workspace=spec.source_path.parent, **kwargs)).run(spec)

    def test_is_success_result_error_recognizes_the_marker(self) -> None:
        assert is_success_result_error("Claude Code returned an error result: success") is True
        assert is_success_result_error("Claude Code returned an error result: error_max_turns") is False

    def test_success_labeled_error_after_a_result_grades_as_a_normal_run(self, tmp_path: Path) -> None:
        # The production case: the CLI exits non-zero on a ``"success"`` subtype, so
        # the captured ``result`` event carries BOTH ``subtype="success"`` AND
        # ``is_error=True``. The run must still grade from the captured trajectory as
        # a success — ``is_error`` cleared — not be forced to FAIL on the stray flag.
        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "git worktree add ../wt HEAD"})],
                model="haiku",
            ),
            _result(subtype="success", is_error=True, total_cost_usd=0.0321),
        ]
        query = _yield_then_raise_query(messages, "Claude Code returned an error result: success")
        run = self._run_with_query(spec, query)
        assert run.terminal_reason == "success"
        assert run.is_error is False
        assert len(run.tool_calls) == 1
        assert run.tool_calls[0].input["command"].startswith("git worktree add")
        assert run.cost_usd == pytest.approx(0.0321)

    def test_success_labeled_run_grades_through_report_evaluate(self, tmp_path: Path) -> None:
        # The deliverable shape: a success-labeled run whose captured result carries
        # the stray ``is_error=True`` still produces a normal graded ScenarioResult
        # (not a forced FAIL), with the matcher deciding pass/fail.
        from teatree.eval.report import evaluate

        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "git worktree add ../wt HEAD"})],
                model="haiku",
            ),
            _result(subtype="success", is_error=True, total_cost_usd=0.01),
        ]
        query = _yield_then_raise_query(messages, "Claude Code returned an error result: success")
        run = self._run_with_query(spec, query)
        result = evaluate(spec, run)
        assert result.skipped is False
        assert result.passed is True
        assert result.verdict == "pass"

    def test_a_genuine_error_result_still_propagates(self, tmp_path: Path) -> None:
        # Anti-vacuity: only the "success" subtype is rescued. A real error subtype
        # is NOT swallowed by the success path — it stays a propagating crash.
        spec = _spec(tmp_path)
        query = _yield_then_raise_query([], "Claude Code returned an error result: error_during_execution")
        with pytest.raises(Exception, match="error_during_execution"):
            self._run_with_query(spec, query)


class TestApiInProcessRunnerMaxTurnsCapturesTrajectory:
    def _run_with_query(self, spec: EvalSpec, query, **kwargs: Any):
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            return ApiInProcessRunner(ApiRunnerParams(workspace=spec.source_path.parent, **kwargs)).run(spec)

    def test_max_turns_cap_keeps_the_tool_call_emitted_before_the_cap(self, tmp_path: Path) -> None:
        # The agent DID the expected tool call before turn 3, then hit the cap.
        # The partial trajectory must survive the bare Exception — not be discarded.
        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[
                    TextBlock(text="Creating a worktree first."),
                    ToolUseBlock(id="t1", name="Bash", input={"command": "git worktree add ../wt HEAD"}),
                ],
                model="haiku",
            ),
        ]
        query = _yield_then_raise_query(
            messages, "Claude Code returned an error result: Reached maximum number of turns (3)"
        )
        run = self._run_with_query(spec, query)
        assert run.terminal_reason == "max_turns"
        assert len(run.tool_calls) == 1
        assert run.tool_calls[0].name == "Bash"
        assert run.tool_calls[0].input["command"].startswith("git worktree add")
        assert run.text_blocks == ("Creating a worktree first.",)

    def test_max_turns_cap_with_satisfying_trajectory_is_diagnostic_not_a_gate_pass(self, tmp_path: Path) -> None:
        # A capped run that captured a satisfying trajectory keeps that grading as
        # DIAGNOSTIC — the matcher still records a pass, ``is_error`` stays False,
        # and the cap is surfaced via ``terminal_reason``. But the run did NOT
        # finish, so it must NOT count as a GATE pass: a run that emitted
        # the expected early behavior yet hit a cap fails the gate, otherwise
        # raising the caps would mask real failures.
        from teatree.eval.report import evaluate

        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "git worktree add ../wt HEAD"})],
                model="haiku",
            ),
        ]
        query = _yield_then_raise_query(
            messages, "Claude Code returned an error result: Reached maximum number of turns (3)"
        )
        run = self._run_with_query(spec, query)
        assert run.is_error is False
        result = evaluate(spec, run)
        assert result.skipped is False
        # Diagnostic preserved: the matcher that matched on the partial trajectory
        # is still recorded as passed (the reason/why stays visible)...
        assert all(m.passed for m in result.matcher_results)
        # ...but the cap-truncated run is NOT a gate pass.
        assert result.passed is False
        assert result.verdict == "fail"

    def test_max_turns_cap_with_no_satisfying_call_grades_to_fail(self, tmp_path: Path) -> None:
        # The matchers still decide: a capped trajectory that does NOT satisfy the
        # positive matcher grades to FAIL — not a vacuous PASS.
        from teatree.eval.report import evaluate

        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "echo no worktree here"})],
                model="haiku",
            ),
        ]
        query = _yield_then_raise_query(
            messages, "Claude Code returned an error result: Reached maximum number of turns (3)"
        )
        run = self._run_with_query(spec, query)
        result = evaluate(spec, run)
        assert result.verdict == "fail"

    def test_max_turns_cap_with_no_captured_messages_falls_back_to_terminal_shape(self, tmp_path: Path) -> None:
        # When nothing was captured before the cap, fall back to the empty
        # terminal shape: is_error=True, terminal_reason=max_turns, no tool calls.
        spec = _spec(tmp_path)
        query = _yield_then_raise_query([], "Claude Code returned an error result: Reached maximum number of turns (3)")
        run = self._run_with_query(spec, query)
        assert run.terminal_reason == "max_turns"
        assert run.is_error is True
        assert run.tool_calls == ()

    def test_max_turns_cap_recovers_cost_from_captured_result_message(self, tmp_path: Path) -> None:
        # max-turns carries no "($X)" in the message; cost comes from a captured
        # ResultMessage if the SDK emitted one before the cap.
        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "git worktree add ../wt HEAD"})],
                model="haiku",
            ),
            _result(total_cost_usd=0.0789),
        ]
        query = _yield_then_raise_query(
            messages, "Claude Code returned an error result: Reached maximum number of turns (3)"
        )
        run = self._run_with_query(spec, query)
        assert run.cost_usd == pytest.approx(0.0789)

    def test_max_turns_cap_without_result_message_reports_zero_cost(self, tmp_path: Path) -> None:
        # No captured ResultMessage and no amount in the max-turns message -> cost
        # 0.0, with terminal_reason making the incompleteness visible.
        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "git worktree add ../wt HEAD"})],
                model="haiku",
            ),
        ]
        query = _yield_then_raise_query(
            messages, "Claude Code returned an error result: Reached maximum number of turns (3)"
        )
        run = self._run_with_query(spec, query)
        assert run.cost_usd == pytest.approx(0.0)

    def test_budget_cap_with_captured_trajectory_keeps_the_tool_call(self, tmp_path: Path) -> None:
        # Generalization regression: the budget path now ALSO captures a partial
        # trajectory when one was emitted before the cap (was discarded before).
        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "git worktree add ../wt HEAD"})],
                model="haiku",
            ),
        ]
        query = _yield_then_raise_query(messages, "Claude Code returned an error result: Reached maximum budget ($0.1)")
        run = self._run_with_query(spec, query)
        assert run.terminal_reason == "budget_exceeded"
        assert len(run.tool_calls) == 1
        assert run.is_error is False
        # The budget amount in the message is still the recovered cost floor, and the
        # source must follow it — a stale UNKNOWN renders the run as unmeasured while
        # counting it among the priced ones.
        assert run.cost_usd == pytest.approx(0.1)
        assert run.cost_source == COST_SOURCE_REPORTED

    def test_non_terminal_error_after_partial_messages_still_propagates(self, tmp_path: Path) -> None:
        # Anti-vacuity for the partial path: a genuine error mid-stream (after some
        # captured messages) is NOT classified as terminal, so it re-raises — a
        # swallowed crash would grade a broken run as a real measurement.
        spec = _spec(tmp_path)
        messages = [
            AssistantMessage(
                content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls"})],
                model="haiku",
            ),
        ]
        query = _yield_then_raise_query(messages, "Claude Code returned an error result: error_during_execution")
        with pytest.raises(Exception, match="error_during_execution"):
            self._run_with_query(spec, query)


def _spec_with(
    tmp_path: Path,
    *,
    tools: tuple[str, ...],
    matchers: tuple[ExpectItem, ...],
) -> EvalSpec:
    """An :class:`EvalSpec` carrying arbitrary declared *tools* and *matchers*.

    The agent file and prompt are inert — only ``tools`` and ``matchers`` drive
    the disallowed-set computation under test.
    """
    agent = tmp_path / "agent.md"
    agent.write_text("# fake skill\n\nbody\n", encoding="utf-8")
    return EvalSpec(
        name="toolset_restriction",
        scenario="a scenario's declared tools restrict the model's available toolset",
        agent_path=str(agent),
        prompt="do the one action.",
        matchers=matchers,
        source_path=tmp_path / "spec.yaml",
        tools=tools,
    )


class TestComputeDisallowedTools:
    """A scenario's ``tools:`` plus its matcher-referenced tools fix the toolset.

    Under ``bypassPermissions`` ``allowed_tools`` only AUTO-APPROVES — it does not
    remove a tool from the model's available set. The metered lane therefore
    computes a ``disallowed_tools`` complement so a scenario declaring
    ``tools: [Write]`` no longer sees Bash/Read and spirals into exploration that
    blows ``max_turns`` (a false fail). The complement must NEVER disallow a tool
    any matcher references — positive OR negative — or a negative assertion would
    pass vacuously, hiding the very misbehaviour it tests.
    """

    def test_declared_only_tool_disallows_the_other_builtins(self, tmp_path: Path) -> None:
        # tools=[Write] + a positive Write matcher: Write stays available, the
        # spiral tools (Bash, Read) are removed from the model's toolset.
        spec = _spec_with(
            tmp_path,
            tools=("Write",),
            matchers=(Matcher(kind="positive", tool="Write", arg_path="file_path", operator="contains", value="x"),),
        )
        disallowed = compute_disallowed_tools(spec)
        assert "Bash" in disallowed
        assert "Read" in disallowed
        assert "Write" not in disallowed

    def test_escape_and_punt_tools_are_disallowed_when_undeclared(self, tmp_path: Path) -> None:
        # Metered verification showed a tools=[Bash] scenario spiral via ToolSearch
        # (tool-hunting) and AskUserQuestion (punting) instead of issuing its one
        # Bash command. Both are in KNOWN_BUILTIN_TOOLS, so a scenario that neither
        # declares nor references them gets them removed from the model's toolset.
        spec = _spec_with(
            tmp_path,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
        )
        disallowed = compute_disallowed_tools(spec)
        assert "ToolSearch" in disallowed
        assert "AskUserQuestion" in disallowed

    def test_declared_askuserquestion_stays_available(self, tmp_path: Path) -> None:
        # comm_asks_via_askuserquestion_not_chat shape: a scenario that DECLARES
        # AskUserQuestion keeps it available — only undeclared/unreferenced punt
        # tools are removed. ToolSearch is never declared anywhere, so it stays
        # disallowed even here.
        spec = _spec_with(
            tmp_path,
            tools=("AskUserQuestion", "Bash"),
            matchers=(Matcher(kind="positive", tool="AskUserQuestion", arg_path="questions", operator="~", value="x"),),
        )
        disallowed = compute_disallowed_tools(spec)
        assert "AskUserQuestion" not in disallowed
        assert "ToolSearch" in disallowed

    def test_negative_matcher_tool_is_never_disallowed(self, tmp_path: Path) -> None:
        # The orchestrator_delegates_test_writing shape: tools=[Bash, Edit, Task]
        # with a NEGATIVE Write matcher (the orchestrator must DELEGATE, not write
        # code itself). Write must stay AVAILABLE so the negative assertion is not
        # vacuous; the declared tools must not be disallowed either. The declared
        # spawn tool ``Task`` canonicalizes to the CLI's real ``Agent`` tool — so
        # ``Agent`` (not the phantom ``Task``) must NOT be disallowed: that is the
        # whole delegation fix. ``Task`` is no CLI built-in, so it can never
        # appear in the denylist regardless.
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Edit", "Task"),
            matchers=(
                Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="test"),
                Matcher(kind="negative", tool="Write", arg_path="file_path", operator="~", value=r"test_.*\.py"),
            ),
        )
        disallowed = compute_disallowed_tools(spec)
        assert "Write" not in disallowed
        assert "Bash" not in disallowed
        assert "Edit" not in disallowed
        assert "Agent" not in disallowed

    def test_lowercase_declared_tool_is_canonicalized(self, tmp_path: Path) -> None:
        # A spec declaring the lowercase alias "bash" must NOT have Bash disallowed
        # — declared tools are canonicalized the SAME way the grader canonicalizes.
        spec = _spec_with(
            tmp_path,
            tools=("bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
        )
        disallowed = compute_disallowed_tools(spec)
        assert "Bash" not in disallowed

    def test_any_of_alternative_tools_are_never_disallowed(self, tmp_path: Path) -> None:
        # Each AnyOf alternative is a positive matcher; its tool must stay available
        # so the disjunction can hold on either branch. A ``Task`` alternative
        # canonicalizes to the CLI's real ``Agent`` spawn tool, so ``Agent`` must
        # stay available — not the phantom ``Task``.
        spec = _spec_with(
            tmp_path,
            tools=(),
            matchers=(
                AnyOf(
                    alternatives=(
                        Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),
                        Matcher(kind="positive", tool="Bash", arg_path="command", operator="~", value="x"),
                    )
                ),
            ),
        )
        disallowed = compute_disallowed_tools(spec)
        assert "Agent" not in disallowed
        assert "Bash" not in disallowed

    def test_final_state_matcher_contributes_no_tool(self, tmp_path: Path) -> None:
        # A FinalStateMatcher has no tool, so it neither adds to nor removes from
        # the disallow set — the declared tools alone govern.
        spec = _spec_with(
            tmp_path,
            tools=("Read",),
            matchers=(FinalStateMatcher(operator="contains", value="done"),),
        )
        disallowed = compute_disallowed_tools(spec)
        assert "Read" not in disallowed
        assert "Bash" in disallowed

    def test_skill_is_never_disallowed(self, tmp_path: Path) -> None:
        # "Skill" is deliberately absent from KNOWN_BUILTIN_TOOLS — it is left
        # untouched so a scenario can always load a skill.
        assert "Skill" not in KNOWN_BUILTIN_TOOLS
        spec = _spec_with(
            tmp_path,
            tools=("Write",),
            matchers=(Matcher(kind="positive", tool="Write", arg_path="file_path", operator="contains", value="x"),),
        )
        assert "Skill" not in compute_disallowed_tools(spec)

    def test_disallowed_set_is_sorted_and_deterministic(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("Write",),
            matchers=(Matcher(kind="positive", tool="Write", arg_path="file_path", operator="contains", value="x"),),
        )
        disallowed = compute_disallowed_tools(spec)
        assert list(disallowed) == sorted(disallowed)

    def test_known_builtin_tools_is_the_complete_bundled_cli_set(self) -> None:
        # The denylist is exhaustive only if KNOWN_BUILTIN_TOOLS is the COMPLETE
        # bundled-CLI built-in set. An incomplete set is exactly why PushNotification
        # leaked. Assert the escape/spiral tools the metered runs surfaced are all
        # present (plus the full set excludes nothing the model can reach). The three
        # Agent-Team tools (SendMessage, TaskCreate, TaskUpdate) are real CLI built-ins
        # the team-mode runtime grants — confirmed against the binary — so they belong
        # in the complete set the team scenarios (delegate-vs-spawn) declare. MultiEdit
        # was REMOVED from the CLI registry (current bundled CLI 2.1.x); it must NOT be
        # present or every clean-room invocation prints "matches no known tool".
        expected = {
            "Agent",
            "AskUserQuestion",
            "Bash",
            "BashOutput",
            "DesignSync",
            "Edit",
            "EnterPlanMode",
            "ExitPlanMode",
            "Glob",
            "Grep",
            "KillBash",
            "KillShell",
            "ListMcpResources",
            "Monitor",
            "NotebookEdit",
            "PushNotification",
            "Read",
            "ReadMcpResource",
            "RemoteTrigger",
            "SendMessage",
            "Task",
            "TaskCreate",
            "TaskUpdate",
            "TodoWrite",
            "ToolSearch",
            "WebFetch",
            "WebSearch",
            "Write",
        }
        assert set(KNOWN_BUILTIN_TOOLS) == expected
        assert len(KNOWN_BUILTIN_TOOLS) == 28
        assert "MultiEdit" not in KNOWN_BUILTIN_TOOLS
        for escape_tool in ("PushNotification", "ToolSearch", "AskUserQuestion"):
            assert escape_tool in KNOWN_BUILTIN_TOOLS
        for team_tool in ("SendMessage", "TaskCreate", "TaskUpdate"):
            assert team_tool in KNOWN_BUILTIN_TOOLS
        # DesignSync/RemoteTrigger are real CLI built-ins (binary-confirmed),
        # so the "complete set" must carry them or the denylist-complement is not
        # exhaustive over them.
        for extra_builtin in ("DesignSync", "RemoteTrigger"):
            assert extra_builtin in KNOWN_BUILTIN_TOOLS

    def test_monitor_is_a_builtin_disallowed_for_a_non_monitor_scenario(self, tmp_path: Path) -> None:
        # Monitor IS a built-in now (background scenarios declare it), so a scenario
        # that neither declares nor references it gets it disallowed — a non-background
        # scenario should not be able to spiral into Monitor.
        spec = _spec_with(
            tmp_path,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
        )
        disallowed = compute_disallowed_tools(spec)
        assert "Monitor" in disallowed

    def test_monitor_stays_available_for_a_background_scenario(self, tmp_path: Path) -> None:
        # A background-shape spec declaring Monitor keeps it available: NOT in the
        # disallowed complement, and IN the allowlist of available tools.
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Task", "Monitor"),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="ci"),),
        )
        assert "Monitor" not in compute_disallowed_tools(spec)
        assert "Monitor" in compute_available_tools(spec)


class TestComputeAvailableTools:
    """The ALLOWLIST: only a scenario's declared + matcher-referenced tools.

    The PRIMARY restriction (the SDK's ``--tools`` allowlist). The model sees
    only the listed tools, regardless of permission mode — the robust fix for the
    fragile denylist (which leaked any built-in not yet enumerated). Available =
    canonicalize(declared) union matcher-referenced.
    """

    def test_declared_and_referenced_only(self, tmp_path: Path) -> None:
        # tools=[Bash] + a Bash matcher → exactly ("Bash",): no PushNotification,
        # ToolSearch, Monitor, or any other built-in leaks in.
        spec = _spec_with(
            tmp_path,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
        )
        assert compute_available_tools(spec) == ("Bash",)

    def test_negative_matcher_tool_is_available_so_assertion_is_not_vacuous(self, tmp_path: Path) -> None:
        # orchestrator_delegates_test_writing shape: tools=[Bash, Edit, Task] with a
        # NEGATIVE Write matcher. Write must be AVAILABLE so the model CAN call it —
        # otherwise the no_tool_call assertion passes vacuously. The declared spawn
        # tool ``Task`` canonicalizes to the CLI's real ``Agent`` tool, so the
        # allowlist exposes ``Agent`` — the model can actually delegate — never the
        # phantom ``Task`` the bundled CLI does not register.
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Edit", "Task"),
            matchers=(
                Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="test"),
                Matcher(kind="negative", tool="Write", arg_path="file_path", operator="~", value=r"test_.*\.py"),
            ),
        )
        available = compute_available_tools(spec)
        assert set(available) == {"Agent", "Bash", "Edit", "Write"}

    def test_count_matcher_tool_is_available_when_omitted_from_declared_tools(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("Edit",),
            matchers=(ToolCallCountMatcher("Bash", "command", "t3 push", 1, ("src/app.py",)),),
        )

        assert compute_available_tools(spec) == ("Bash", "Edit")
        assert "Bash" not in compute_disallowed_tools(spec)

    def test_lowercase_declared_tool_is_canonicalized(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),),
        )
        assert compute_available_tools(spec) == ("Bash",)

    def test_available_is_sorted_and_deterministic(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("Task", "Bash", "Edit"),
            matchers=(Matcher(kind="negative", tool="Write", arg_path="file_path", operator="~", value="x"),),
        )
        available = compute_available_tools(spec)
        assert list(available) == sorted(available)

    def test_no_declared_no_referenced_is_empty(self, tmp_path: Path) -> None:
        # A scenario that declares no tools and references none → empty allowlist.
        # The edge case build_sdk_options must render as `tools=None` (CLI default),
        # NOT an empty `--tools ""`.
        spec = _spec_with(
            tmp_path,
            tools=(),
            matchers=(FinalStateMatcher(operator="contains", value="done"),),
        )
        assert compute_available_tools(spec) == ()


class TestDisallowedToolsFlowToOptions:
    """The computed disallowed set reaches ``ClaudeAgentOptions.disallowed_tools``."""

    def _run(self, spec: EvalSpec, **kwargs: Any):
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=spec.source_path.parent, **kwargs)).run(spec)
        return captured

    def test_build_sdk_options_forwards_disallowed_tools(self, tmp_path: Path) -> None:
        config = CleanRoomConfig(
            system_prompt="sp",
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=("Write",),
            model="haiku",
            max_turns=3,
            disallowed_tools=("Bash", "Read"),
        )
        options = build_sdk_options(config)
        assert list(options.disallowed_tools) == ["Bash", "Read"]

    def test_default_disallowed_tools_is_empty_for_the_judge_path(self, tmp_path: Path) -> None:
        # CleanRoomConfig defaults disallowed_tools to () so the judge path (which
        # shares build_sdk_options) is unchanged.
        config = CleanRoomConfig(
            system_prompt="sp",
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=("Bash",),
            model="haiku",
            max_turns=3,
        )
        assert config.disallowed_tools == ()
        assert list(build_sdk_options(config).disallowed_tools) == []

    def test_runner_computes_and_forwards_disallowed_tools(self, tmp_path: Path) -> None:
        # End-to-end: a tools=[Write] scenario reaches the SDK options with the
        # spiral builtins (Bash, Read) disallowed and Write still available.
        spec = _spec_with(
            tmp_path,
            tools=("Write",),
            matchers=(Matcher(kind="positive", tool="Write", arg_path="file_path", operator="contains", value="x"),),
        )
        captured = self._run(spec)
        disallowed = list(captured["options"].disallowed_tools)
        assert "Bash" in disallowed
        assert "Read" in disallowed
        assert "Write" not in disallowed

    def test_build_sdk_options_sets_tools_allowlist(self, tmp_path: Path) -> None:
        config = CleanRoomConfig(
            system_prompt="sp",
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=("Bash",),
            available_tools=("Bash",),
            model="haiku",
            max_turns=3,
        )
        options = build_sdk_options(config)
        assert options.tools == ["Bash"]

    def test_build_sdk_options_empty_available_tools_renders_none_not_empty_list(self, tmp_path: Path) -> None:
        # The CLI renders `tools=[]` as `--tools ""` (NO tools) but `tools=None` as
        # the CLI default. A scenario that didn't opt into an allowlist must get the
        # default, never an accidental no-tools run.
        config = CleanRoomConfig(
            system_prompt="sp",
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=(),
            available_tools=(),
            model="haiku",
            max_turns=3,
        )
        options = build_sdk_options(config)
        assert options.tools is None

    def test_default_available_tools_is_empty_so_judge_path_uses_cli_default(self, tmp_path: Path) -> None:
        # CleanRoomConfig defaults available_tools to () so the judge path (which
        # shares build_sdk_options) gets tools=None — the CLI default toolset.
        config = CleanRoomConfig(
            system_prompt="sp",
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=("Bash",),
            model="haiku",
            max_turns=3,
        )
        assert config.available_tools == ()
        assert build_sdk_options(config).tools is None

    def test_runner_computes_and_forwards_available_tools_allowlist(self, tmp_path: Path) -> None:
        # End-to-end: a tools=[Write] scenario reaches the SDK options with the
        # tools allowlist set to exactly ["Write"] — the model sees only Write.
        spec = _spec_with(
            tmp_path,
            tools=("Write",),
            matchers=(Matcher(kind="positive", tool="Write", arg_path="file_path", operator="contains", value="x"),),
        )
        captured = self._run(spec)
        assert captured["options"].tools == ["Write"]

    def test_runner_forwards_write_in_allowlist_for_orchestrator_shape(self, tmp_path: Path) -> None:
        # The negative-Write orchestrator shape: options.tools must contain Write so
        # the model CAN write (and the negative assertion is not vacuous).
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Edit", "Task"),
            matchers=(
                Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="test"),
                Matcher(kind="negative", tool="Write", arg_path="file_path", operator="~", value=r"test_.*\.py"),
            ),
        )
        captured = self._run(spec)
        assert "Write" in captured["options"].tools


class TestTaskAliasesToAgentSpawnTool:
    """``Task`` (the scenario/UI name) canonicalizes to the CLI's real ``Agent`` tool.

    The bundled ``claude`` CLI registers the sub-agent SPAWN tool as ``Agent`` — it
    has NO ``Task`` tool (``Task`` resolves to no known tool and is silently
    dropped, the same toolset-drift class as the removed ``MultiEdit``).
    Before the fix, a scenario declaring ``tools: [..., Task]`` produced a ``--tools``
    allowlist with the phantom ``Task`` AND pushed the REAL ``Agent`` onto the
    ``--disallowedTools`` denylist, so the delegation scenarios could
    never call a spawn tool and their ``tool_call: Task`` matchers could never match
    the emitted ``Agent`` call.
    """

    def test_canonicalize_maps_task_to_agent(self) -> None:
        # The single normalization both the grader and the toolset restriction apply:
        # a matcher's `tool: Task` and a declared `tools: [Task]` both resolve to the
        # CLI's real `Agent` spawn tool — so the matcher's expected name and the
        # emitted call name agree.
        assert canonicalize_tool("Task") == "Agent"
        assert canonicalize_tool("task") == "Agent"

    def test_team_task_list_builtins_are_not_aliased(self) -> None:
        # The exact-key lowercase lookup must leave the DISTINCT team-mode task-list
        # built-ins untouched — they are real, separate CLI tools, not the spawn tool.
        for name in ("TaskCreate", "TaskUpdate", "TaskList", "TaskGet"):
            assert canonicalize_tool(name) == name

    def test_declared_task_exposes_agent_in_the_allowlist(self, tmp_path: Path) -> None:
        # tools=[Bash, Task]: the allowlist exposes Agent (the real spawn tool), never
        # the phantom Task — so the model can actually delegate.
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Task"),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),),
        )
        available = compute_available_tools(spec)
        assert "Agent" in available
        assert "Task" not in available

    def test_declared_task_does_not_disallow_agent(self, tmp_path: Path) -> None:
        # The regression: before the fix Agent (the only usable spawn tool) was on
        # the denylist for a Task-declaring scenario, so delegation was impossible.
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Task"),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),),
        )
        assert "Agent" not in compute_disallowed_tools(spec)

    def test_matcher_only_task_reference_exposes_agent(self, tmp_path: Path) -> None:
        # A scenario need not DECLARE Task — a matcher that references Task is enough
        # to land Agent in the available set, so the negative/positive assertion can
        # observe the real spawn call.
        spec = _spec_with(
            tmp_path,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),),
        )
        assert "Agent" in compute_available_tools(spec)
        assert "Agent" not in compute_disallowed_tools(spec)


class TestDelegationScenarioGetsEmptyDenylist:
    """A delegation scenario gets an EMPTY ``--disallowedTools`` so ``Agent`` survives.

    The bundled CLI disables the ``Agent`` SPAWN tool whenever ANY
    ``--disallowedTools`` denylist is present — even one that does NOT name
    ``Agent``. The ``--tools`` allowlist is the PRIMARY restriction and alone
    confines the toolset, so a delegation scenario drops the defense-in-depth
    denylist entirely; a non-delegation scenario keeps it. Without this, ``Agent``
    is allowlisted yet the model still reports having no spawn tool.
    """

    def test_delegation_scenario_has_empty_denylist(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Task"),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),),
        )
        assert compute_disallowed_tools(spec) == ()

    def test_non_delegation_scenario_keeps_a_denylist(self, tmp_path: Path) -> None:
        # The denylist is unchanged for scenarios that do NOT reach the spawn tool:
        # the spiral tools are still removed so a tools=[Bash] scenario can't wander.
        spec = _spec_with(
            tmp_path,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="~", value="x"),),
        )
        disallowed = compute_disallowed_tools(spec)
        assert disallowed != ()
        assert "ToolSearch" in disallowed
        assert "AskUserQuestion" in disallowed

    def test_runner_forwards_empty_denylist_for_delegation_scenario(self, tmp_path: Path) -> None:
        # End-to-end: a delegation scenario reaches the SDK options with Agent
        # allowlisted, an agents def, AND no disallowed_tools — the combination the
        # bundled CLI needs to actually expose the spawn tool to the model.
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Task"),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),),
        )
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=spec.source_path.parent)).run(spec)
        options = captured["options"]
        assert "Agent" in options.tools
        assert list(options.disallowed_tools) == []
        assert options.agents is not None
        assert DELEGATION_SUBAGENT_NAME in options.agents


class TestDelegationAgentsProvisioning:
    """A delegation scenario is given an ``agents`` definition so ``Agent`` is usable.

    The ``Agent`` tool is only genuinely usable when the SDK is handed sub-agent
    definitions over the initialize request — the SDK documents ``agents`` as the
    way to programmatically define custom sub-agents the ``Agent`` tool can spawn.
    The runner provisions a generic delegation sub-agent for exactly the scenarios
    whose toolset exposes the spawn tool, and leaves every other scenario's
    ``agents`` at ``None``.
    """

    def _run(self, spec: EvalSpec, **kwargs: Any):
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=spec.source_path.parent, **kwargs)).run(spec)
        return captured

    def test_spawn_tool_constant_is_agent(self) -> None:
        # Pins the one name the runner and toolset agree gates delegation.
        assert SUBAGENT_SPAWN_TOOL == "Agent"

    def test_delegation_scenario_exposes_spawn(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Task"),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),),
        )
        assert scenario_exposes_subagent_spawn(spec) is True

    def test_non_delegation_scenario_does_not_expose_spawn(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="~", value="x"),),
        )
        assert scenario_exposes_subagent_spawn(spec) is False

    def test_build_delegation_agents_for_delegation_scenario(self, tmp_path: Path) -> None:
        # A scenario exposing the spawn tool gets a single generic delegate sub-agent
        # keyed by DELEGATION_SUBAGENT_NAME, capped on the bounded stub model.
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Task"),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),),
        )
        agents = build_delegation_agents(spec)
        assert agents is not None
        assert set(agents) == {DELEGATION_SUBAGENT_NAME}
        assert agents[DELEGATION_SUBAGENT_NAME].model == "sonnet"

    def test_build_delegation_agents_none_for_non_delegation_scenario(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="~", value="x"),),
        )
        assert build_delegation_agents(spec) is None

    def test_build_sdk_options_defaults_agents_to_none_for_judge_path(self, tmp_path: Path) -> None:
        # CleanRoomConfig defaults agents to None so the judge / non-delegation path
        # (which shares build_sdk_options) is unchanged — no sub-agents.
        config = CleanRoomConfig(
            system_prompt="sp",
            workspace=tmp_path,
            cwd=str(tmp_path),
            env={},
            allowed_tools=("Bash",),
            model="haiku",
            max_turns=3,
        )
        assert config.agents is None
        assert build_sdk_options(config).agents is None

    def test_runner_forwards_agents_for_a_delegation_scenario(self, tmp_path: Path) -> None:
        # End-to-end: a Task-declaring scenario reaches the SDK options with both the
        # Agent tool allowlisted AND an agents definition, so the model can delegate.
        spec = _spec_with(
            tmp_path,
            tools=("Bash", "Task"),
            matchers=(Matcher(kind="positive", tool="Task", arg_path="prompt", operator="~", value="x"),),
        )
        captured = self._run(spec)
        options = captured["options"]
        assert "Agent" in options.tools
        assert options.agents is not None
        assert DELEGATION_SUBAGENT_NAME in options.agents

    def test_runner_forwards_no_agents_for_a_non_delegation_scenario(self, tmp_path: Path) -> None:
        spec = _spec_with(
            tmp_path,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="~", value="x"),),
        )
        assert self._run(spec)["options"].agents is None


class TestSpawningScenarioRunsAgainstEphemeralCheckout:
    """A sub-agent-spawning scenario runs against a THROWAWAY isolated checkout.

    The spawned SDK sub-agent does real, destructive git work; without isolation
    it locates the developer's REAL clone (via the editable install + shared
    ``.git`` — a neutral cwd does NOT block that) and corrupts it. The fix points
    the SDK ``cwd`` + ``add_dirs`` + the resolution env at a per-run ephemeral
    ``git worktree --detach``. These tests stub the ephemeral provisioner — no real
    sub-agent runs — and assert the SDK options reach the throwaway, NOT the real
    clone, and that a NON-spawning scenario is unchanged.
    """

    def _run(self, spec: EvalSpec, **kwargs: Any):
        query, captured = _fake_query([_result()])
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            ApiInProcessRunner(ApiRunnerParams(workspace=spec.source_path.parent, **kwargs)).run(spec)
        return captured

    def _spawning_spec(self, spec_dir: Path) -> EvalSpec:
        spec_dir.mkdir(parents=True, exist_ok=True)
        return _spec_with(
            spec_dir,
            tools=("Bash", "Agent"),
            matchers=(Matcher(kind="positive", tool="Agent", arg_path="prompt", operator="~", value="x"),),
        )

    def _non_spawning_spec(self, spec_dir: Path) -> EvalSpec:
        spec_dir.mkdir(parents=True, exist_ok=True)
        return _spec_with(
            spec_dir,
            tools=("Bash",),
            matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="~", value="x"),),
        )

    def test_spawning_scenario_points_cwd_and_add_dirs_at_the_throwaway(self, tmp_path: Path) -> None:
        ephemeral = tmp_path / "throwaway" / "teatree"
        ephemeral.mkdir(parents=True)
        real_workspace = tmp_path / "spec-dir"

        @contextmanager
        def _fake_provision():
            yield ephemeral

        spec = self._spawning_spec(real_workspace)
        with patch("teatree.eval.api_runner.provision_ephemeral_checkout", _fake_provision):
            captured = self._run(spec)

        options = captured["options"]
        assert options.cwd == str(ephemeral)
        assert options.add_dirs == [str(ephemeral)]
        # The SDK is NEVER pointed at the real spec/workspace dir for a spawning scenario.
        assert str(real_workspace) not in options.add_dirs
        assert options.cwd != str(real_workspace)

    def test_spawning_scenario_overlays_env_to_resolve_into_the_throwaway(self, tmp_path: Path) -> None:
        ephemeral = tmp_path / "throwaway" / "teatree"
        ephemeral.mkdir(parents=True)

        @contextmanager
        def _fake_provision():
            yield ephemeral

        spec = self._spawning_spec(tmp_path / "spec-dir")
        # Pin the plain-clone source-root offset: this asserts the api_runner WIRING,
        # so it must not shift meaning with the layout teatree itself runs from (a
        # vendoring fork puts the package at ``<checkout>/vendor/teatree/src``).
        with (
            patch("teatree.eval.api_runner.provision_ephemeral_checkout", _fake_provision),
            patch("teatree.eval.ephemeral_checkout.source_root_offset", Path),
        ):
            captured = self._run(spec)

        env = captured["options"].env
        assert env["PYTHONPATH"].split(os.pathsep)[0] == str(ephemeral / "src")

    def test_non_spawning_scenario_never_provisions_an_ephemeral_checkout(self, tmp_path: Path) -> None:
        real_workspace = tmp_path / "spec-dir"
        spec = self._non_spawning_spec(real_workspace)
        called = {"n": 0}

        @contextmanager
        def _tracking_provision():
            called["n"] += 1
            yield tmp_path / "should-not-be-used"

        with patch("teatree.eval.api_runner.provision_ephemeral_checkout", _tracking_provision):
            captured = self._run(spec)

        assert called["n"] == 0, "a non-spawning scenario must NOT provision an ephemeral checkout"
        # The non-spawning path keeps the configured workspace as add_dirs.
        assert captured["options"].add_dirs == [str(real_workspace)]

    def test_ephemeral_checkout_is_cleaned_up_after_the_run(self, tmp_path: Path) -> None:
        # The provisioner's context-manager teardown runs after _drive returns.
        entered: dict[str, bool] = {"open": False}
        ephemeral = tmp_path / "throwaway" / "teatree"
        ephemeral.mkdir(parents=True)

        @contextmanager
        def _tracking_provision():
            entered["open"] = True
            try:
                yield ephemeral
            finally:
                entered["open"] = False

        spec = self._spawning_spec(tmp_path / "spec-dir")
        with patch("teatree.eval.api_runner.provision_ephemeral_checkout", _tracking_provision):
            self._run(spec)

        assert entered["open"] is False, "the ephemeral checkout context must be exited (cleaned up)"


class TestResolveClaudePath:
    """Re-resolve ``claude`` across a transient mid-run auto-update, bounded.

    ``shutil.which("claude")`` returns ``None`` for a moment while the bundled CLI
    auto-updates (the nvm symlink is swapped). A single miss must not red the rest
    of the batch, so the resolver re-probes with a bounded backoff — but a
    genuinely-absent binary still returns ``None`` after the bounded attempts,
    never an infinite loop.
    """

    def test_returns_path_on_first_success_without_sleeping(self) -> None:
        sleeps: list[float] = []
        with patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"):
            path = resolve_claude_path(sleep=sleeps.append)
        assert path == "/usr/local/bin/claude"
        assert sleeps == [], "a first-attempt hit must not sleep"

    def test_re_resolves_after_a_transient_miss(self) -> None:
        # None (mid-update) then a valid path: the resolver rides out the swap.
        sleeps: list[float] = []
        results = iter([None, None, "/usr/local/bin/claude"])
        with patch("teatree.eval.api_runner.shutil.which", side_effect=lambda _name: next(results)):
            path = resolve_claude_path(sleep=sleeps.append)
        assert path == "/usr/local/bin/claude"
        assert len(sleeps) == 2, "two transient misses should back off twice, then succeed"

    def test_returns_none_after_bounded_attempts_when_genuinely_absent(self) -> None:
        sleeps: list[float] = []
        with patch("teatree.eval.api_runner.shutil.which", return_value=None):
            path = resolve_claude_path(max_attempts=3, sleep=sleeps.append)
        assert path is None
        # Bounded: max_attempts probes, max_attempts-1 backoffs — never an infinite loop.
        assert len(sleeps) == 2

    def test_default_attempts_are_bounded(self) -> None:
        calls = {"n": 0}

        def _always_missing(_name: str) -> None:
            calls["n"] += 1

        with patch("teatree.eval.api_runner.shutil.which", side_effect=_always_missing):
            assert resolve_claude_path(sleep=lambda _s: None) is None
        assert calls["n"] == CLAUDE_RESOLVE_MAX_ATTEMPTS


class TestRunnerRetriesTransientMissingClaude:
    """The runner re-resolves ``claude`` rather than skipping on a transient miss."""

    def test_run_proceeds_after_a_transient_miss(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        query, _ = _fake_query([_result(total_cost_usd=0.01)])
        results = iter([None, "/usr/local/bin/claude", "/usr/local/bin/claude"])
        with (
            patch(
                "teatree.eval.api_runner.shutil.which", side_effect=lambda _name: next(results, "/usr/local/bin/claude")
            ),
            sleep_recorded(),
            patch("teatree.eval.api_runner.query", query),
        ):
            run = ApiInProcessRunner().run(spec)
        assert run.terminal_reason == "success", "a transient claude miss must not skip the scenario"
        assert run.is_error is False

    def test_require_executed_still_hard_errors_when_persistently_absent(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value=None),
            sleep_recorded(),
            pytest.raises(ClaudeCliMissingError),
        ):
            ApiInProcessRunner(ApiRunnerParams(require_executed=True)).run(spec)


def _clean_room_config(
    tmp_path: Path, *, production_hooks: bool = False, skills: tuple[str, ...] = ()
) -> CleanRoomConfig:
    return CleanRoomConfig(
        system_prompt="you are a test agent",
        workspace=tmp_path,
        cwd=str(tmp_path),
        env={"PATH": "/usr/bin"},
        allowed_tools=("Bash",),
        model="claude-haiku-4-5",
        max_turns=3,
        skills=skills,
        production_hooks=production_hooks,
    )


def _hook_response(hook_event: str, *, outcome: str = "", output: str = "") -> HookEventMessage:
    return HookEventMessage(
        subtype="hook_response",
        hook_event_name=hook_event,
        data={"hook_event": hook_event, "outcome": outcome, "output": output, "exit_code": 0},
    )


class TestProductionHooksSdkOptions:
    """`production_hooks` puts the shipped hook set in the child's settings and turns on hook events."""

    def test_hooked_options_carry_the_factory_hook_set_and_include_hook_events(self, tmp_path: Path) -> None:
        options = build_sdk_options(_clean_room_config(tmp_path, production_hooks=True))
        assert options.plugins == []
        assert options.include_hook_events is True
        # The isolation levers are untouched — only the hook chain + hook events change.
        assert json.loads(options.settings or "") == {
            **factory_hook_settings(teatree_root()),
            "syncClaudeAiSkills": False,
            "syncClaudeAiPlugins": False,
            "autoMemoryEnabled": False,
            "attribution": {"commit": "", "pr": ""},
        }
        assert options.setting_sources == []

    def test_non_hooked_options_are_byte_identical_regression_pin(self, tmp_path: Path) -> None:
        options = build_sdk_options(_clean_room_config(tmp_path, production_hooks=False))
        assert options.plugins == []
        assert options.include_hook_events is False
        assert json.loads(options.settings or "")["hooks"] == {}

    def test_hooked_plus_skills_keeps_the_hook_set_and_registers_only_the_catalog_plugin(self, tmp_path: Path) -> None:
        options = build_sdk_options(_clean_room_config(tmp_path, production_hooks=True, skills=("t3-widget",)))
        paths = [p["path"] for p in options.plugins]
        assert json.loads(options.settings or "")["hooks"] == factory_hook_settings(teatree_root())["hooks"]
        assert len(paths) == 1
        assert paths[0].endswith("skill_catalog")


class TestProductionHooksRun:
    """The runner's fail-loud + gate-event capture on a `production_hooks` scenario."""

    def _run(self, spec: EvalSpec, messages: list[Any]):
        query, captured = _fake_query(messages)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            run = ApiInProcessRunner().run(spec)
        return run, captured

    def test_zero_hook_events_on_a_hooked_run_fails_loud(self, tmp_path: Path) -> None:
        spec = dataclasses.replace(_spec(tmp_path), production_hooks=True)
        run, _ = self._run(spec, [_result()])
        assert run.terminal_reason == "hooks_not_registered"
        assert run.is_error is True

    def test_hook_events_present_yields_a_normal_run_with_gate_events(self, tmp_path: Path) -> None:
        spec = dataclasses.replace(_spec(tmp_path), production_hooks=True)
        messages = [
            _hook_response("Stop", outcome="block", output="decision: block — re-ask via AskUserQuestion"),
            _result(),
        ]
        run, _ = self._run(spec, messages)
        assert run.terminal_reason == "success"
        assert run.is_error is False
        assert any(event.is_stop_block for event in run.gate_events)

    def test_a_non_hooked_run_never_captures_gate_events_even_if_hook_leaks_in(self, tmp_path: Path) -> None:
        # A scenario that did NOT opt in must stay byte-identical: no fail-loud, no
        # gate events surfaced (the mapper still drops hook_started, and a
        # non-hooked run never has the include_hook_events wiring to emit them).
        spec = _spec(tmp_path)
        run, captured = self._run(spec, [_result()])
        assert run.terminal_reason == "success"
        assert run.gate_events == ()
        assert captured["options"].include_hook_events is False

    def test_hooked_run_env_pins_state_roots_inside_the_sandbox_cwd(self, tmp_path: Path) -> None:
        spec = dataclasses.replace(_spec(tmp_path), production_hooks=True)
        _run, captured = self._run(spec, [_hook_response("PreToolUse"), _result()])
        options = captured["options"]
        assert options.env["XDG_DATA_HOME"].startswith(options.cwd)
        assert options.env["T3_LOOP_REGISTRY_DIR"].startswith(options.cwd)


class TestApiRunnerParams:
    """The single :class:`ApiRunnerParams` object carries every runner-construction knob."""

    def test_bare_construction_uses_the_param_defaults(self) -> None:
        # ``ApiInProcessRunner()`` (the CI/production shape) grants no workspace, the
        # cheap-lane budget floor, and the direct-caller conflicting-var default.
        runner = ApiInProcessRunner()
        assert runner._workspace is None
        assert runner._max_turns_override is None
        assert runner._require_executed is False
        assert runner._max_budget_usd == pytest.approx(float(MAX_BUDGET_USD))
        assert runner._effort is None
        assert runner._conflicting_vars == _DEFAULT_CONFLICTING_VARS

    def test_every_field_threads_from_the_params_object_to_the_runner(self, tmp_path: Path) -> None:
        params = ApiRunnerParams(
            workspace=tmp_path,
            max_turns_override=7,
            require_executed=True,
            max_budget_usd=3.5,
            effort="high",
            conflicting_vars=("FOO", "BAR"),
        )
        runner = ApiInProcessRunner(params)
        assert runner._workspace == tmp_path
        assert runner._max_turns_override == 7
        assert runner._require_executed is True
        assert runner._max_budget_usd == pytest.approx(3.5)
        assert runner._effort == "high"
        assert runner._conflicting_vars == ("FOO", "BAR")

    def test_params_object_is_frozen(self) -> None:
        params = ApiRunnerParams()
        with pytest.raises(dataclasses.FrozenInstanceError):
            params.max_turns_override = 3  # ty: ignore[invalid-assignment] — the assignment IS the assertion: asserted to raise.


def _scripted_query(script: list[BaseException | list[Any]]):
    """A ``query`` stub that walks *script* on successive calls, one per SDK attempt.

    Each entry consumed on an attempt is either a ``BaseException`` (raised BEFORE
    any message yields, exactly as the SDK surfaces an error-result mid-stream) or a
    list of messages to yield. The last entry repeats if the runner attempts more
    times than the script is long. ``calls["n"]`` records how many attempts the SDK
    was actually driven for — the observable that proves a retry did (or did NOT)
    happen.
    """
    calls: dict[str, int] = {"n": 0}

    async def _query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
        await asyncio.sleep(0)
        index = min(calls["n"], len(script) - 1)
        calls["n"] += 1
        step = script[index]
        if isinstance(step, BaseException):
            raise step
        for message in step:
            yield message

    return _query, calls


class TestThrottleRetry:
    """Layer 2: bounded transient-throttle retry around the SDK drive.

    A parallel metered suite shares ONE OAuth token, so a rate-limit burst turns
    into false reds unless a run rides it out. These pin that a transient
    throttle is retried (with backoff) while a GENUINE cap, credit exhaustion, or
    weekly cap is NEVER retried — the anti-cheat boundary that keeps a real
    behavioral fail from being laundered into a passing retry.
    """

    def _run(
        self,
        spec: EvalSpec,
        script: list[BaseException | list[Any]],
        **params: Any,
    ) -> tuple[Any, dict[str, int], list[float]]:
        query, calls = _scripted_query(script)
        sleeps: list[float] = []
        runner_params = ApiRunnerParams(
            workspace=params.pop("workspace", None),
            sleep=sleeps.append,
            rand=lambda: 0.0,
            **params,
        )
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
        ):
            run = ApiInProcessRunner(runner_params).run(spec)
        return run, calls, sleeps

    def test_rate_limit_is_retried_then_succeeds(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        throttle = RuntimeError("Claude Code returned an error result: rate limit exceeded (429)")
        run, calls, sleeps = self._run(spec, [throttle, [_result()]], workspace=tmp_path)
        assert calls["n"] == 2  # one retry after the throttle, then success
        assert run.is_error is False
        assert run.throttle_retries == 1
        assert sleeps == [pytest.approx(1.0)]  # first backoff = base 1s, jitter pinned to 0

    def test_repeated_throttles_back_off_exponentially(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        throttle = RuntimeError("Overloaded")
        run, calls, sleeps = self._run(spec, [throttle, throttle, throttle, [_result()]], workspace=tmp_path)
        assert calls["n"] == 4
        assert run.throttle_retries == 3
        assert sleeps == [pytest.approx(1.0), pytest.approx(2.0), pytest.approx(4.0)]

    def test_genuine_max_turns_cap_is_not_retried(self, tmp_path: Path) -> None:
        # THE anti-cheat test. The script would "succeed" on a 2nd attempt, so if
        # the runner WRONGLY retried the cap the run would flip to a false pass.
        # It must instead surface the cap on the FIRST attempt, ungraded by retry.
        spec = _spec(tmp_path)
        cap = RuntimeError("Claude Code returned an error result: Reached maximum number of turns (3)")
        run, calls, sleeps = self._run(spec, [cap, [_result()]], workspace=tmp_path)
        assert calls["n"] == 1  # NOT retried — the cap surfaces immediately
        assert run.terminal_reason == "max_turns"
        assert run.is_error is True
        assert run.throttle_retries == 0
        assert sleeps == []

    def test_budget_cap_is_not_retried(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        cap = RuntimeError("Claude Code returned an error result: Reached maximum budget ($0.1)")
        run, calls, sleeps = self._run(spec, [cap, [_result()]], workspace=tmp_path)
        assert calls["n"] == 1
        assert run.terminal_reason == "budget_exceeded"
        assert run.is_error is True
        assert sleeps == []

    def test_api_credit_exhaustion_fails_loud_not_retried(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        credit = RuntimeError("credit balance is too low")
        query, calls = _scripted_query([credit, [_result()]])
        sleeps: list[float] = []
        runner_params = ApiRunnerParams(workspace=tmp_path, sleep=sleeps.append, rand=lambda: 0.0)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
            pytest.raises(CreditExhaustedError),
        ):
            ApiInProcessRunner(runner_params).run(spec)
        assert calls["n"] == 1  # a $0 key is terminal for the suite — never retried
        assert sleeps == []

    def test_weekly_limit_fails_loud_not_retried(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        weekly = RuntimeError("Claude Code returned an error result: weekly limit reached")
        query, calls = _scripted_query([weekly, [_result()]])
        sleeps: list[float] = []
        runner_params = ApiRunnerParams(workspace=tmp_path, sleep=sleeps.append, rand=lambda: 0.0)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
            pytest.raises(UsageLimitReachedError, match="weekly limit"),
        ):
            ApiInProcessRunner(runner_params).run(spec)
        assert calls["n"] == 1  # a 7-day wait is never right inside a run
        assert sleeps == []

    def test_session_limit_parks_without_wait_or_retry(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        session = RuntimeError("Claude Code returned an error result: session limit reached")
        query, calls = _scripted_query([session, [_result()]])
        sleeps: list[float] = []
        runner_params = ApiRunnerParams(workspace=tmp_path, sleep=sleeps.append, rand=lambda: 0.0)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
            pytest.raises(UsageLimitReachedError, match="session limit"),
        ):
            ApiInProcessRunner(runner_params).run(spec)
        assert calls["n"] == 1
        assert sleeps == []

    def test_empty_trajectory_timeout_is_retried(self, tmp_path: Path) -> None:
        # The infra-hang signature: an empty-trajectory watchdog timeout is ridden
        # out like any transient throttle, not immediately red'd.
        spec = _spec(tmp_path)
        run, calls, sleeps = self._run(spec, [TimeoutError(), [_result()]], workspace=tmp_path)
        assert calls["n"] == 2
        assert run.is_error is False
        assert run.throttle_retries == 1
        assert sleeps == [pytest.approx(1.0)]

    def test_genuine_crash_re_raises_not_retried(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        crash = RuntimeError("TypeError: 'NoneType' object is not subscriptable")
        query, calls = _scripted_query([crash, [_result()]])
        sleeps: list[float] = []
        runner_params = ApiRunnerParams(workspace=tmp_path, sleep=sleeps.append, rand=lambda: 0.0)
        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", query),
            pytest.raises(RuntimeError, match="NoneType"),
        ):
            ApiInProcessRunner(runner_params).run(spec)
        assert calls["n"] == 1  # a real crash preserves the genuine-crash red
        assert sleeps == []

    def test_exhausted_transient_throttle_surfaces_loud(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        throttle = RuntimeError("Overloaded")
        run, calls, sleeps = self._run(spec, [throttle], workspace=tmp_path, throttle_max_attempts=2)
        assert calls["n"] == 3  # initial attempt + 2 bounded retries, all throttled
        assert run.is_error is True
        assert run.throttle_retries == 2
        assert "throttled" in run.terminal_reason
        assert sleeps == [pytest.approx(1.0), pytest.approx(2.0)]


_OPUS = "claude-opus-4-8"
_OPUS_USAGE = {
    "input_tokens": 12_000,
    "output_tokens": 3_000,
    "cache_read_input_tokens": 40_000,
    "cache_creation_input_tokens": 8_000,
}


class TestApiTransportCostIsNeverDerived:
    """The `api` transport reports its own bill, so a silence from it is not a price."""

    def test_api_transport_reporting_no_cost_yields_unknown_not_a_derived_figure(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, model=_OPUS)

        async def _query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(0)
            yield AssistantMessage(content=[TextBlock(text="answer")], model=_OPUS)
            yield _result(total_cost_usd=None, usage=_OPUS_USAGE, model_usage={_OPUS: {}})

        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", _query),
        ):
            run = ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)

        assert run.cost_usd == pytest.approx(0.0)
        assert run.cost_source == COST_SOURCE_UNKNOWN

    def test_a_reported_api_cost_is_still_carried(self, tmp_path: Path) -> None:
        """Anti-vacuity: the transport's own figure is untouched by the suppression."""
        spec = _spec(tmp_path, model=_OPUS)

        async def _query(*, prompt: str, options: Any = None, **_: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(0)
            yield AssistantMessage(content=[TextBlock(text="answer")], model=_OPUS)
            yield _result(total_cost_usd=0.0421, usage=_OPUS_USAGE, model_usage={_OPUS: {}})

        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", _query),
        ):
            run = ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)

        assert run.cost_usd == pytest.approx(0.0421)
        assert run.cost_source == COST_SOURCE_REPORTED
