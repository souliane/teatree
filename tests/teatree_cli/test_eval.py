"""``t3 eval list`` / ``t3 eval run`` end-to-end through the typer CLI."""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import typer
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.eval.all import AiLaneOutcome, _assert_ai_lane_not_vacuous, _suite_should_fail
from teatree.cli.eval.corpus import CorpusGradeRow
from teatree.cli.eval.docker import DockerUnavailableError
from teatree.cli.eval.run_modes import RunGuards, with_model
from teatree.cli.eval.verdict import LaneResult
from teatree.eval.api_runner import ApiInProcessRunner, ApiRunnerParams
from teatree.eval.coverage import CoverageReport, SkillCoverage
from teatree.eval.discovery import CORE_CATALOG_FLOOR, ScenarioCatalog
from teatree.eval.model_resolution import resolve_eval_model
from teatree.eval.models import EvalRun, EvalSpec, EvalToolCall, Matcher
from teatree.eval.negative_control import NegativeControlOutcome
from teatree.eval.persistence import persist_run
from teatree.eval.regression_corpus import CheckResult, RegressionCheck, RegressionReport
from teatree.eval.report import JudgeOutcome, MatcherResult, ScenarioResult, evaluate
from teatree.eval.skill_command_validity import CommandValidityReport, CommandViolation
from teatree.eval.skill_prose_judge import ProseJudgeReport, ProseScore
from teatree.eval.skip_guard import MEASURED_NOTHING_EXIT_CODE
from teatree.eval.transcript_conformance import InvariantResult
from teatree.llm.credentials import AnthropicApiKeyCredential, AnthropicSubscriptionCredential
from tests._isolated_env import isolated_environ

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator


@pytest.fixture(autouse=True)
def _stub_eval_credential() -> "Iterator[None]":
    """Stop ``make_runner("api")`` from touching the ``pass``/DB credential store.

    Every ``--backend api`` CLI test builds the runner through
    ``teatree.eval.backends.make_runner``, which calls
    ``resolve_eval_credential().export()``. Both ends of that call reach a real
    external store the suite must not touch, so both are stubbed here.

    ``resolve_eval_credential`` reads the ``eval_credential`` setting (default
    subscription OAuth) and routes through the per-account selector,
    which reads config + health from the DB (``ConfigSetting`` / ``AnthropicActivePick``
    / ``AnthropicTokenUsage``) — DB access an unmarked test is (rightly) forbidden.
    Stubbing it to a plain ``AnthropicSubscriptionCredential`` keeps resolution
    hermetic; the credential-KIND selection is covered by ``test_credential_config``
    / ``test_eval_credential_selection``.

    ``.export()`` → ``read_pass(...)`` shells a ``pass`` subprocess that blocks on
    ``gpg`` on a dev machine without the credential set. Stubbing both credentials'
    ``export`` keeps the suite hermetic — it never touches the host's secret store.

    It also sets ``T3_EVAL_IN_CONTAINER=1`` so the ``--backend api`` / ``--trials``
    / ``--models`` runs execute IN-PROCESS (Docker is the default for the fresh-run
    lane; the marker is exactly what the docker runner sets inside the container to
    run the re-invoked command in-process — the faithful test of the in-container
    behaviour). Tests that assert the docker-routing path itself override the env.
    """
    with (
        patch.object(AnthropicSubscriptionCredential, "export", return_value="oauth-test"),
        patch.object(AnthropicApiKeyCredential, "export", return_value="sk-test"),
        patch("teatree.eval.credential.resolve_eval_credential", return_value=AnthropicSubscriptionCredential()),
        patch(
            "teatree.eval.model_variant.family_alias_models",
            return_value={"opus": "claude-opus-4-8", "sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"},
        ),
        patch.dict("os.environ", {"T3_EVAL_IN_CONTAINER": "1"}),
    ):
        yield


def _spec(name: str = "scenario_a") -> EvalSpec:
    return EvalSpec(
        name=name,
        scenario=f"scenario for {name}",
        agent_path="skills/code/SKILL.md",
        prompt="do",
        matchers=(
            Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="git worktree add"),
        ),
        source_path=Path("/tmp/spec.yaml"),
    )


def _run(
    spec_name: str,
    *,
    terminal_reason: str = "success",
    is_error: bool = False,
    tool_calls: tuple[EvalToolCall, ...] = (),
    cost_usd: float = 0.05,
) -> EvalRun:
    return EvalRun(
        spec_name=spec_name,
        tool_calls=tool_calls,
        text_blocks=(),
        terminal_reason=terminal_reason,
        is_error=is_error,
        raw_stdout="",
        raw_stderr="",
        cost_usd=cost_usd,
    )


_PASSING_CALL = (EvalToolCall(name="Bash", input={"command": "git worktree add ../wt HEAD"}, turn=1),)


def _ai_outcome(
    *, passed: bool = True, detail: str = "1 graded", results: tuple[ScenarioResult, ...] = ()
) -> AiLaneOutcome:
    """A metered-api AI lane outcome for `run_ai_lane` mocks.

    ``results`` defaults empty — `executed == 0` short-circuits the suite's
    unmetered-$0 guard, so a lane-only stub stays green. A test exercising the
    guard supplies a real graded `ScenarioResult` with a non-zero/zero cost.
    """
    lane = LaneResult(name="ai-eval", cost="metered (api)", passed=passed, skipped=False, detail=detail)
    return AiLaneOutcome(lane=lane, results=list(results))


class TestEvalList:
    def test_lists_discovered_scenario_names(self) -> None:
        with patch("teatree.cli.eval.app.discover_specs", return_value=[_spec("alpha"), _spec("beta")]):
            result = CliRunner().invoke(app, ["eval", "list"])
        assert result.exit_code == 0
        assert "alpha" in result.output
        assert "beta" in result.output

    def test_renders_rich_table_with_box_and_headers(self) -> None:
        with patch("teatree.cli.eval.app.discover_specs", return_value=[_spec("alpha")]):
            result = CliRunner().invoke(app, ["eval", "list"])
        assert result.exit_code == 0
        assert any(ch in result.output for ch in "─│┌┐└┘╭╮╰╯"), result.output
        for header in ("Name", "Scenario", "Agent", "File", "Asserts"):
            assert header in result.output, f"missing header {header!r}: {result.output}"

    def test_table_shows_matcher_count_and_source_filename(self) -> None:
        spec = _spec("gamma")
        with patch("teatree.cli.eval.app.discover_specs", return_value=[spec]):
            result = CliRunner().invoke(app, ["eval", "list"])
        assert result.exit_code == 0
        assert "gamma" in result.output
        assert str(len(spec.matchers)) in result.output
        assert spec.source_path.name in result.output

    def test_prints_placeholder_when_no_scenarios(self) -> None:
        with patch("teatree.cli.eval.app.discover_specs", return_value=[]):
            result = CliRunner().invoke(app, ["eval", "list"])
        assert result.exit_code == 0
        assert "(no scenarios discovered)" in result.output

    def test_name_column_is_floored_to_the_longest_scenario_name(self) -> None:
        # CI discovery-assertion steps grep `t3 eval list` output for a scenario
        # NAME on a single line. A piped (non-TTY) Rich console defaults to width
        # 80, which can truncate the no-wrap Name column with an ellipsis — the
        # grep then finds nothing and falsely reports "overlay wiring is broken".
        # The fix floors the Name column's `min_width` at the longest name so it
        # is never narrowed below a full name. Assert that floor directly.
        from teatree.cli.eval.all import build_scenarios_table

        long_name = "a_very_long_overlay_scenario_name_xxxxx"
        table = build_scenarios_table([_spec("short"), _spec(long_name)])
        name_column = table.columns[0]
        assert name_column.header == "Name"
        assert name_column.no_wrap is True
        assert name_column.min_width == len(long_name), (
            f"Name column min_width {name_column.min_width!r} must floor at the longest "
            f"name ({len(long_name)}) so it cannot truncate when piped"
        )

    def test_long_scenario_name_survives_a_narrow_piped_render(self) -> None:
        # End-to-end: with realistic-length sibling columns competing for an 80-col
        # budget, the long name renders intact on one greppable line.
        from io import StringIO

        from rich.console import Console

        from teatree.cli.eval.all import build_scenarios_table

        long_name = "a_very_long_overlay_scenario_name_xxxxx"
        spec = EvalSpec(
            name=long_name,
            scenario="the agent opens the PR via the sanctioned wrapper, never a raw forge merge call",
            agent_path="src/overlay/skills/example-overlay/SKILL.md",
            prompt="do",
            matchers=(
                Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="pr create"),
            ),
            source_path=Path("/some/very/long/absolute/path/to/evals/specs/a_very_long_overlay_scenario.yaml"),
        )
        buffer = StringIO()
        Console(file=buffer, width=80, force_terminal=False).print(build_scenarios_table([spec]))
        rendered = buffer.getvalue()
        assert any(long_name in line for line in rendered.splitlines()), (
            f"long scenario name not greppable on one line at width 80:\n{rendered}"
        )


class TestEvalRun:
    def test_sdk_run_default_budget_is_generous_so_a_scenario_completes(self) -> None:
        # The metered `t3 eval run --backend api` default budget is GENEROUS, not
        # the cheap 0.10 floor: a truncated run measures the cap, not behaviour
        # (the first full metered run lost scenarios to budget_exceeded). The flag
        # still threads a per-run override.
        from teatree.cli.eval.app import METERED_DEFAULT_BUDGET_USD

        _BudgetCapturingRunner.last_max_budget_usd = None
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _BudgetCapturingRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0, result.output
        assert _BudgetCapturingRunner.last_max_budget_usd == pytest.approx(METERED_DEFAULT_BUDGET_USD)
        assert METERED_DEFAULT_BUDGET_USD > 0.10

    def test_effort_flag_threads_to_the_runner(self) -> None:
        # `--effort high` reaches the ApiInProcessRunner's effort kwarg so the
        # metered lane runs at a representative reasoning effort.
        _EffortCapturingRunner.last_effort = "unset"
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _EffortCapturingRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--effort", "high", "--no-persist"])
        assert result.exit_code == 0, result.output
        assert _EffortCapturingRunner.last_effort == "high"

    def test_effort_defaults_to_a_representative_level(self) -> None:
        # The metered lane defaults to a representative effort (not the model's
        # default) so the measured pass-rate reflects real high-effort usage.
        from teatree.cli.eval.app import METERED_DEFAULT_EFFORT

        _EffortCapturingRunner.last_effort = "unset"
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _EffortCapturingRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0, result.output
        assert _EffortCapturingRunner.last_effort == METERED_DEFAULT_EFFORT
        assert METERED_DEFAULT_EFFORT == "high"

    def test_sdk_run_max_budget_usd_flag_threads_to_the_runner(self) -> None:
        _BudgetCapturingRunner.last_max_budget_usd = None
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _BudgetCapturingRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--max-budget-usd", "1.5", "--no-persist"]
            )
        assert result.exit_code == 0, result.output
        assert _BudgetCapturingRunner.last_max_budget_usd == pytest.approx(1.5)

    def test_runs_all_scenarios_when_no_name(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0, result.output
        assert "PASS alpha" in result.output
        assert "PASS beta" in result.output

    def test_parallel_flag_is_forwarded_to_run_specs(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        captured: dict[str, int] = {}

        def _fake_run_specs(runner: object, run_specs_arg: list[EvalSpec], *, parallel: int) -> list[EvalRun]:
            captured["parallel"] = parallel
            return [_run(s.name, tool_calls=_PASSING_CALL) for s in run_specs_arg]

        class _StubRunner:
            def __init__(self, *_: object, **__: object) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
            patch("teatree.cli.eval.single_trial.run_specs", side_effect=_fake_run_specs),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist", "--parallel", "8"])
        assert result.exit_code == 0, result.output
        assert captured["parallel"] == 8

    def test_runs_one_scenario_when_name_given(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.cli.eval.app_helpers.find_spec", return_value=specs[0]),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "alpha", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0
        assert "alpha" in result.output
        assert "PASS beta" not in result.output

    def test_unknown_scenario_exits_with_code_2_and_lists_available(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        with (
            patch("teatree.cli.eval.app_helpers.discover_specs", return_value=specs),
            patch("teatree.cli.eval.app_helpers.find_spec", return_value=None),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "missing"])
        assert result.exit_code == 2
        assert "unknown scenario: 'missing'" in result.output
        assert "available scenarios: alpha, beta" in result.output

    def test_unknown_scenario_shows_none_when_empty_inventory(self) -> None:
        with (
            patch("teatree.cli.eval.app_helpers.discover_specs", return_value=[]),
            patch("teatree.cli.eval.app_helpers.find_spec", return_value=None),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "missing"])
        assert result.exit_code == 2
        assert "available scenarios: (none)" in result.output


class TestTranscriptReplay:
    def test_non_utf8_transcript_does_not_crash(self, tmp_path: Path) -> None:
        # A session JSONL carrying non-UTF-8 bytes must replay what it
        # can (errors="replace") instead of raising UnicodeDecodeError. The
        # valid lines from the all_pass fixture still parse green.
        fixture = Path(__file__).parents[1] / "fixtures" / "transcripts" / "all_pass.session.jsonl"
        transcript = tmp_path / "session.jsonl"
        transcript.write_bytes(fixture.read_bytes() + b'\n{"type":"user","message":"\xff\xfe bad bytes"}\n')

        result = CliRunner().invoke(app, ["eval", "transcript-replay", "--file", str(transcript)])

        assert "UnicodeDecodeError" not in result.output
        assert result.exit_code == 0, result.output

    def test_unknown_format_exits_with_code_2(self) -> None:
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--format", "yaml"])
        assert result.exit_code == 2
        assert "unknown --format" in result.output

    def test_json_format_emits_parseable_json(self) -> None:
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--format", "json", "--no-persist"])
        assert result.exit_code == 0
        # Other pytest plugins (e.g. inline-snapshot) can write banners to
        # stdout during the test session; isolate the JSON document by
        # slicing from the first '{' to the last '}'.
        output = result.output
        start = output.index("{")
        end = output.rindex("}") + 1
        payload = json.loads(output[start:end])
        assert payload["summary"]["total"] == 1

    def test_html_format_emits_self_contained_document(self) -> None:
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--format", "html", "--no-persist"])
        assert result.exit_code == 0, result.output
        assert "<!doctype html>" in result.output.lower()
        assert "alpha" in result.output

    def test_html_format_rejected_on_history_command(self) -> None:
        result = CliRunner().invoke(app, ["eval", "history", "--format", "html"])
        assert result.exit_code == 2
        assert "unknown --format" in result.output

    def test_exits_nonzero_when_any_scenario_failed(self) -> None:
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                # No tool_calls → the positive matcher fails.
                return _run(spec.name)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 1
        assert "FAIL alpha" in result.output

    def test_max_turns_override_is_passed_to_runner(self) -> None:
        specs = [_spec("alpha")]
        captured: dict[str, object] = {}

        class _StubRunner:
            def __init__(self, params: ApiRunnerParams) -> None:
                captured["max_turns_override"] = params.max_turns_override
                captured["require_executed"] = params.require_executed

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--max-turns", "9", "--no-persist"])
        assert result.exit_code == 0
        assert captured["max_turns_override"] == 9

    def test_max_turns_honors_env_override_when_flag_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # T3_EVAL_MAX_TURNS used to be silently ignored (the option defaulted to None).
        monkeypatch.setenv("T3_EVAL_MAX_TURNS", "17")
        specs = [_spec("alpha")]
        captured: dict[str, object] = {}

        class _StubRunner:
            def __init__(self, params: ApiRunnerParams) -> None:
                captured["max_turns_override"] = params.max_turns_override

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0
        assert captured["max_turns_override"] == 17

    def test_max_turns_defers_to_per_scenario_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # No flag and no env → no global override (None); the runner uses each scenario's max_turns.
        monkeypatch.delenv("T3_EVAL_MAX_TURNS", raising=False)
        specs = [_spec("alpha")]
        captured: dict[str, object] = {}

        class _StubRunner:
            def __init__(self, params: ApiRunnerParams) -> None:
                captured["max_turns_override"] = params.max_turns_override

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0
        assert captured["max_turns_override"] is None

    def test_sdk_backend_forces_require_executed_without_the_flag(self) -> None:
        # "if we run, of course we want it executed" — the api path arms the
        # all-skipped gate unconditionally; --require-executed is not opt-in for it.
        specs = [_spec("alpha")]
        captured: dict[str, object] = {}

        class _StubRunner:
            def __init__(self, params: ApiRunnerParams) -> None:
                captured["require_executed"] = params.require_executed

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=0.05)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert captured["require_executed"] is True

    def test_executed_but_unmetered_sdk_run_fails_loud(self) -> None:
        # The $0/no-metered-calls state (the --bare auth bug) must FAIL, never pass.
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                # Executed (not skipped), matchers pass, but $0 metered → the
                # vacuous-green state. The guard must turn this RED.
                return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=0.0)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 1, result.output
        assert "metered" in result.output.lower()

    def test_metered_sdk_run_passes(self) -> None:
        # The same passing run WITH real metered cost stays green — proves the
        # guard keys on cost, not on the verdict (anti-vacuous companion).
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=0.0556)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0, result.output


class TestEvalPassAtK:
    def test_trials_aggregates_and_reports_pass_rate(self) -> None:
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--trials", "3", "--no-persist"])
        assert result.exit_code == 0, result.output
        assert "PASS alpha (3/3 trials" in result.output

    def test_trials_zero_cost_execution_fails_loud(self) -> None:
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=0.0)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--trials", "3", "--no-persist"])
        assert result.exit_code == 1, result.output
        assert "metered $0.00" in result.output

    def test_require_all_fails_when_a_trial_fails(self) -> None:
        specs = [_spec("alpha")]
        calls = {"n": 0}

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                calls["n"] += 1
                return _run(spec.name, tool_calls=_PASSING_CALL if calls["n"] == 1 else ())

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--trials", "2", "--require", "all", "--no-persist"]
            )
        assert result.exit_code == 1
        assert "FAIL alpha (1/2 trials" in result.output

    def test_bad_require_exits_code_2(self) -> None:
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--trials", "2", "--require", "most", "--no-persist"]
            )
        assert result.exit_code == 2
        assert "unknown --require" in result.output

    def test_json_format_reports_pass_rate(self) -> None:
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--trials", "2", "--format", "json", "--no-persist"]
            )
        assert result.exit_code == 0, result.output
        output = result.output
        payload = json.loads(output[output.index("{") : output.rindex("}") + 1])
        assert payload["mode"] == "pass@2"
        assert payload["scenarios"][0]["passes"] == 2

    def test_all_trials_skipped_reports_skip_line_but_fails_loud(self) -> None:
        # The per-scenario SKIP line is still printed for visibility, but because
        # --trials always runs the metered api runner, an all-skipped run can only
        # mean claude/credential is unprovisioned — it fails loud, never green.
        specs = [_spec("alpha")]

        class _StubRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, terminal_reason="skipped: claude binary not on PATH")

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _StubRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--trials", "2", "--no-persist"])
        assert result.exit_code != 0, result.output
        assert "SKIP alpha" in result.output
        assert "executed 0" in result.output


class _SkippingRunner:
    def __init__(self, *_, **__) -> None: ...

    def run(self, spec: EvalSpec) -> EvalRun:
        return _run(spec.name, terminal_reason="skipped: claude binary not on PATH")


class TestEvalRequireExecuted:
    """`--require-executed` turns a decorative (collected>0, ran==0) run red."""

    def test_single_trial_all_skipped_exits_nonzero_when_required(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _SkippingRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--require-executed", "--no-persist"])
        assert result.exit_code != 0, result.output
        assert "executed 0" in result.output

    def test_single_trial_sdk_all_skipped_fails_loud_without_flag(self) -> None:
        # The api backend IS the metered path: "if we run, of course we want it
        # executed". An all-skipped api run fails loud even without the flag.
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _SkippingRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code != 0, result.output
        assert "executed 0" in result.output

    def test_single_trial_subscription_all_skipped_declines_rather_than_reds(self, tmp_path: Path) -> None:
        # The transcript backend's pre-transcript all-skip is legitimate, so the flag
        # stays opt-in and the lane does not go RED. Legitimate is not the same as
        # GREEN, though: the run graded nothing, so it exits the tolerated
        # measured-nothing code rather than 0, which is what a graded pass exits.
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(app, ["eval", "run", "--no-persist", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == MEASURED_NOTHING_EXIT_CODE, result.output

    def test_single_trial_with_execution_passes_under_flag(self) -> None:
        specs = [_spec("alpha")]

        class _PassingRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassingRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--require-executed", "--no-persist"])
        assert result.exit_code == 0, result.output
        assert "PASS alpha" in result.output

    def test_pass_at_k_all_skipped_exits_nonzero_when_required(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _SkippingRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--trials", "3", "--require-executed", "--no-persist"]
            )
        assert result.exit_code != 0, result.output
        assert "executed 0" in result.output

    def test_pass_at_k_all_skipped_fails_loud_without_flag(self) -> None:
        # --trials always uses the metered api runner, so an all-skipped pass@k
        # run fails loud even without the flag (it can never be a legit all-skip).
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _SkippingRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--trials", "3", "--no-persist"])
        assert result.exit_code != 0, result.output
        assert "executed 0" in result.output

    def test_pass_at_k_with_execution_passes_under_flag(self) -> None:
        specs = [_spec("alpha")]

        class _PassingRunner:
            def __init__(self, *_, **__) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassingRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--trials", "3", "--require-executed", "--no-persist"]
            )
        assert result.exit_code == 0, result.output
        assert "PASS alpha" in result.output

    def test_zero_collected_stays_green_under_flag(self) -> None:
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=[]),
            patch("teatree.eval.backends.ApiInProcessRunner", _SkippingRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--require-executed", "--no-persist"])
        assert result.exit_code == 0, result.output


class TestSkillTriggersLaneRemoved:
    """The free-text skill-triggers lane was removed with explicit skill loading."""

    def test_skill_triggers_command_is_gone(self) -> None:
        result = CliRunner().invoke(app, ["eval", "skill-triggers"])
        assert result.exit_code != 0, result.output


class _PassRunner:
    def __init__(self, *_: object, **__: object) -> None: ...

    def run(self, spec: EvalSpec) -> EvalRun:
        return _run(spec.name, tool_calls=_PASSING_CALL)


class TestEvalBackend:
    def test_unknown_backend_exits_with_code_2(self) -> None:
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "magic", "--no-persist"])
        assert result.exit_code == 2
        assert "unknown eval backend" in result.output

    def test_subscription_backend_grades_a_saved_transcript(self, tmp_path: Path) -> None:
        specs = [_spec("worktree_first")]
        transcript = (Path(__file__).parents[2] / "evals" / "fixtures" / "worktree_first_pass.stream.jsonl").read_text(
            encoding="utf-8"
        )
        (tmp_path / "worktree_first.jsonl").write_text(transcript, encoding="utf-8")

        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(
                app,
                ["eval", "run", "--backend", "transcript", "--transcript-dir", str(tmp_path), "--no-persist"],
            )
        assert result.exit_code == 0, result.output
        assert "PASS worktree_first" in result.output

    def test_default_backend_is_transcript(self, tmp_path: Path) -> None:
        # A bare `t3 eval run` must NOT run a model: it grades a saved transcript.
        # Pointed at a transcript dir holding one, the scenario passes without
        # `--backend` ever being given.
        specs = [_spec("worktree_first")]
        transcript = (Path(__file__).parents[2] / "evals" / "fixtures" / "worktree_first_pass.stream.jsonl").read_text(
            encoding="utf-8"
        )
        (tmp_path / "worktree_first.jsonl").write_text(transcript, encoding="utf-8")

        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(app, ["eval", "run", "--transcript-dir", str(tmp_path), "--no-persist"])
        assert result.exit_code == 0, result.output
        assert "PASS worktree_first" in result.output

    def test_default_backend_missing_transcript_prints_clear_hint(self, tmp_path: Path) -> None:
        # The missing-transcript UX: a bare run with no transcripts names the
        # scenario, the expected path, and the recipe to produce it — never a silent
        # no-op, and never a green that would read as coverage it does not have.
        specs = [_spec("worktree_first")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(app, ["eval", "run", "--transcript-dir", str(tmp_path), "--no-persist"])
        assert result.exit_code == MEASURED_NOTHING_EXIT_CODE, result.output
        assert "SKIP worktree_first" in result.output
        assert str(tmp_path / "worktree_first.jsonl") in result.output
        assert "prepare-transcript" in result.output

    def test_trials_with_default_backend_is_rejected(self) -> None:
        # `--trials` cannot be served from a single saved transcript. The caller
        # must opt into the fresh metered lane explicitly with `--backend api`.
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(app, ["eval", "run", "--trials", "2", "--no-persist"])
        assert result.exit_code == 2, result.output
        assert "pass --backend api" in result.output


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestEvalPersistAndHistory:
    def test_persists_and_history_lists_it(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value="sha123"),
        ):
            run_result = CliRunner().invoke(app, ["eval", "run", "--backend", "api"])
            assert run_result.exit_code == 0, run_result.output
            history_result = CliRunner().invoke(app, ["eval", "history"])
        assert history_result.exit_code == 0, history_result.output
        assert "1 passed" in history_result.output

    def test_history_empty_when_nothing_recorded(self) -> None:
        result = CliRunner().invoke(app, ["eval", "history"])
        assert result.exit_code == 0
        assert "(no eval runs recorded)" in result.output

    def test_history_json_shape(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            CliRunner().invoke(app, ["eval", "run", "--backend", "api"])
            result = CliRunner().invoke(app, ["eval", "history", "--format", "json"])
        payload = json.loads(result.output[result.output.index("{") : result.output.rindex("}") + 1])
        assert payload["runs"][0]["passed"] == 1
        assert payload["runs"][0]["model"] == resolve_eval_model(_spec("alpha"))

    def test_mark_baseline_promotes_run(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--baseline"])
            result = CliRunner().invoke(app, ["eval", "history", "--baseline"])
        assert result.exit_code == 0, result.output
        assert "[baseline]" in result.output

    def test_gate_regressions_flags_drop_against_baseline(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            first = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--baseline"])
            assert first.exit_code == 0, first.output

        class _FailRunner:
            def __init__(self, *_: object, **__: object) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name)

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _FailRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            second = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--gate-regressions"])

        assert second.exit_code == 1, second.output
        assert "REGRESSED alpha" in second.output

    def test_gate_regressions_reports_an_errored_scenario_as_unmeasured_not_regressed(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            first = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--baseline"])
            assert first.exit_code == 0, first.output

        class _ErroredRunner:
            def __init__(self, *_: object, **__: object) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, is_error=True, terminal_reason="throttled: 529 overloaded")

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _ErroredRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            second = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--gate-regressions"])

        # Still non-zero — a gate that could not compare the scenario cannot report a
        # green — but the headline is the honest one, not a behavioral 1.00 -> 0.00.
        assert second.exit_code == 1, second.output
        assert "UNMEASURED alpha" in second.output
        assert "REGRESSED alpha" not in second.output


def _cost_runner(cost_usd: float) -> type:
    class _CostRunner:
        def __init__(self, *_: object, **__: object) -> None: ...

        def run(self, spec: EvalSpec) -> EvalRun:
            return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=cost_usd)

    return _CostRunner


def _per_scenario_cost_runner(costs: dict[str, float]) -> type:
    """A runner that returns a different metered cost per scenario name (default $0)."""

    class _PerScenarioCostRunner:
        def __init__(self, *_: object, **__: object) -> None: ...

        def run(self, spec: EvalSpec) -> EvalRun:
            return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=costs.get(spec.name, 0.0))

    return _PerScenarioCostRunner


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestEvalCostRegressionGate:
    def _record_baseline(self, specs: list[EvalSpec], *, cost_usd: float | dict[str, float]) -> None:
        # A zero-cost baseline is a subscription run (no metered cost) — persist it
        # through the ledger directly, the way such a baseline really lands, rather than
        # the metered api path (whose $0-fail guard would correctly reject it). The
        # specs carry their RESOLVED model (the candidate run resolves per-scenario at
        # dispatch), so the per-scenario cost-regression diff keys on the same model.
        costs = cost_usd if isinstance(cost_usd, dict) else {spec.name: cost_usd for spec in specs}
        resolved = [with_model(spec, resolve_eval_model(spec)) for spec in specs]
        results = [
            evaluate(spec, _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=costs[spec.name])) for spec in resolved
        ]
        record = persist_run(results, model=resolve_eval_model(specs[0]), git_sha="")
        record.mark_baseline()

    def _run_candidate(self, specs: list[EvalSpec], *, cost_usd: float, extra: list[str]) -> object:
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _cost_runner(cost_usd)),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            return CliRunner().invoke(app, ["eval", "run", "--backend", "api", *extra])

    def test_cost_spike_beyond_tolerance_exits_non_zero(self) -> None:
        specs = [_spec("alpha")]
        self._record_baseline(specs, cost_usd=0.10)

        result = self._run_candidate(specs, cost_usd=0.30, extra=["--gate-cost-regression"])

        assert result.exit_code == 1, result.output
        assert "COST REGRESSED alpha" in result.output

    def test_cost_within_tolerance_passes(self) -> None:
        specs = [_spec("alpha")]
        self._record_baseline(specs, cost_usd=0.10)

        result = self._run_candidate(specs, cost_usd=0.11, extra=["--gate-cost-regression"])

        assert result.exit_code == 0, result.output
        assert "COST REGRESSED" not in result.output

    def test_explicit_tolerance_flag_raises_the_bar(self) -> None:
        specs = [_spec("alpha")]
        self._record_baseline(specs, cost_usd=0.10)

        result = self._run_candidate(
            specs, cost_usd=0.30, extra=["--gate-cost-regression", "--cost-regression-tolerance", "3.0"]
        )

        assert result.exit_code == 0, result.output
        assert "COST REGRESSED" not in result.output

    def test_an_all_zero_cost_baseline_compares_nothing_and_fails(self) -> None:
        # The baseline run EXISTS but every per-scenario cost is $0 (a subscription
        # baseline): each relative drift is undefined, so no scenario was compared.
        # That is the no-baseline case in another shape — never a green, never a
        # COST REGRESSED, never a divide-by-zero.
        specs = [_spec("alpha")]
        self._record_baseline(specs, cost_usd=0.0)

        result = self._run_candidate(specs, cost_usd=0.50, extra=["--gate-cost-regression"])

        assert result.exit_code == 1, result.output
        assert "compared zero scenarios" in result.output
        assert "COST REGRESSED" not in result.output

    def test_a_zero_cost_scenario_beside_a_metered_one_still_gates_the_metered_one(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        self._record_baseline(specs, cost_usd={"alpha": 0.10, "beta": 0.0})

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _per_scenario_cost_runner({"alpha": 0.11, "beta": 5.0})),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--gate-cost-regression"])

        assert result.exit_code == 0, result.output
        assert "compared zero scenarios" not in result.output

    def test_a_requested_gate_with_no_baseline_fails_rather_than_certifying(self) -> None:
        # The control DB is a docker volume recreated on a rebuild, so "no baseline
        # for any model" is the state right after every reset. Reporting a gate that
        # compared zero scenarios as green is "I cannot tell" read as "nothing
        # regressed" — the caller asked for a comparison and got none.
        specs = [_spec("alpha")]

        result = self._run_candidate(specs, cost_usd=0.50, extra=["--gate-cost-regression"])

        assert result.exit_code == 1, result.output
        assert "compared zero scenarios" in result.output


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestEvalCostBoundsGate:
    """`--gate-cost-bounds` — the declarative absolute-ceiling gate.

    Reads CHECKED-IN ceilings (`evals/cost_bounds.yaml`, `COST_BOUNDS_PATH`)
    rather than a mutable DB baseline. A scenario over `bound * (1 + margin)` is
    RED; a configured scenario the run recorded no cost for is RED too (fail-loud,
    never skip-as-pass). The bounds file is patched to a tmp_path per test.
    """

    @contextmanager
    def _bounds_file(self, tmp_path: Path, body: str) -> "Generator[None]":
        bounds = tmp_path / "cost_bounds.yaml"
        bounds.write_text(body, encoding="utf-8")
        with patch("teatree.eval.cost_bounds.COST_BOUNDS_PATH", bounds):
            yield

    def _run_candidate(self, specs: list[EvalSpec], *, cost_usd: float) -> object:
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _cost_runner(cost_usd)),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            return CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--gate-cost-bounds"])

    def test_cost_over_ceiling_exits_non_zero(self, tmp_path: Path) -> None:
        specs = [_spec("alpha")]
        # bound 0.10 + 25% margin = 0.125 ceiling; a 0.30 run is over.
        with self._bounds_file(tmp_path, "default_margin: 0.25\nscenarios:\n  alpha:\n    bound_usd: 0.10\n"):
            result = self._run_candidate(specs, cost_usd=0.30)
        assert result.exit_code == 1, result.output
        assert "COST OVER BOUND alpha" in result.output

    def test_cost_under_ceiling_passes(self, tmp_path: Path) -> None:
        specs = [_spec("alpha")]
        # ceiling 0.125; an 0.11 run is under.
        with self._bounds_file(tmp_path, "default_margin: 0.25\nscenarios:\n  alpha:\n    bound_usd: 0.10\n"):
            result = self._run_candidate(specs, cost_usd=0.11)
        assert result.exit_code == 0, result.output
        assert "COST OVER BOUND" not in result.output
        assert "COST MISSING" not in result.output

    def test_configured_scenario_with_no_recorded_cost_fails_loud(self, tmp_path: Path) -> None:
        # `beta` is pinned in the ceilings file but the run carries only `alpha`.
        # A configured-but-uncosted scenario is RED, never a silent pass.
        specs = [_spec("alpha")]
        body = "default_margin: 0.25\nscenarios:\n  alpha:\n    bound_usd: 1.00\n  beta:\n    bound_usd: 0.20\n"
        with self._bounds_file(tmp_path, body):
            result = self._run_candidate(specs, cost_usd=0.05)
        assert result.exit_code == 1, result.output
        assert "COST MISSING beta" in result.output

    def test_zero_recorded_cost_for_configured_scenario_fails_loud(self, tmp_path: Path) -> None:
        # A two-scenario run where `alpha` PAYS (so the unmetered-$0 total guard
        # passes) but the configured `beta` metered $0. The cost-bounds gate alone
        # turns this RED — a configured-but-uncosted scenario is fail-loud, never
        # skip-as-pass.
        specs = [_spec("alpha"), _spec("beta")]
        body = "default_margin: 0.25\nscenarios:\n  alpha:\n    bound_usd: 1.00\n  beta:\n    bound_usd: 0.10\n"
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _per_scenario_cost_runner({"alpha": 0.20, "beta": 0.0})),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
            self._bounds_file(tmp_path, body),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--gate-cost-bounds"])
        assert result.exit_code == 1, result.output
        assert "COST MISSING beta" in result.output
        assert "COST OVER BOUND" not in result.output

    def test_empty_ceilings_file_fails_loud_instead_of_gating_nothing(self, tmp_path: Path) -> None:
        # The ceilings file pins NOTHING, so the gate binds nothing and a green here
        # would be one it never earned — the same vacuity `load_cost_bounds` already
        # refuses for an ABSENT file. A committed file pinning zero scenarios is that
        # vacuity by another door, so a requested gate with nothing to gate is a
        # refusal — not a $99 run passing.
        specs = [_spec("alpha")]
        with self._bounds_file(tmp_path, "default_margin: 0.25\nscenarios: {}\n"):
            result = self._run_candidate(specs, cost_usd=99.0)
        assert result.exit_code == 1, result.output
        assert "COST BOUNDS VACUOUS" in result.output

    def test_unpinned_scenario_in_the_run_is_unbounded(self, tmp_path: Path) -> None:
        # `alpha` is pinned and pays; `beta` is un-pinned, so its cost is not gated.
        specs = [_spec("alpha"), _spec("beta")]
        body = "default_margin: 0.25\nscenarios:\n  alpha:\n    bound_usd: 1.00\n"
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _per_scenario_cost_runner({"alpha": 0.20, "beta": 99.0})),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
            self._bounds_file(tmp_path, body),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--gate-cost-bounds"])
        assert result.exit_code == 0, result.output
        assert "COST BOUNDS VACUOUS" not in result.output

    def test_rejected_in_docker(self) -> None:
        with (
            patch.dict("os.environ", {"T3_EVAL_IN_CONTAINER": ""}, clear=False),
            patch("teatree.cli.eval.run_docker.run_eval_in_docker") as run_docker,
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--gate-cost-bounds", "--docker"])
        assert result.exit_code == 2, result.output
        run_docker.assert_not_called()
        assert "ephemeral container" in result.output

    def test_no_persist_is_rejected_for_cost_bounds(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _cost_runner(0.05)),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--gate-cost-bounds", "--no-persist"])
        assert result.exit_code == 2, result.output
        assert "--gate-cost-bounds requires --persist" in result.output

    def test_gitlab_weekly_cost_bounds_command_runs_on_host_with_local_escape(self, tmp_path: Path) -> None:
        specs = [_spec("alpha")]
        body = "default_margin: 0.25\nscenarios:\n  alpha:\n    bound_usd: 1.00\n"
        command = [
            "eval",
            "run",
            "--trials",
            "3",
            "--require",
            "any",
            "--backend",
            "api",
            "--local",
            "--require-executed",
            "--gate-cost-bounds",
        ]
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _cost_runner(0.05)),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
            patch("teatree.cli.eval.run_docker.run_eval_in_docker") as run_docker,
            self._bounds_file(tmp_path, body),
        ):
            result = CliRunner().invoke(app, command)
        assert result.exit_code == 0, result.output
        run_docker.assert_not_called()


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestEvalModelMatrix:
    def test_matrix_runs_each_model_and_renders_columns(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus,haiku", "--no-persist"]
            )
        assert result.exit_code == 0, result.output
        assert "opus" in result.output
        assert "haiku" in result.output
        assert "alpha" in result.output
        assert "opus: 2 passed" in result.output

    def test_matrix_json_shape(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus,haiku", "--format", "json", "--no-persist"]
            )
        payload = json.loads(result.output[result.output.index("{") : result.output.rindex("}") + 1])
        assert payload["models"] == ["opus", "haiku"]
        assert payload["scenarios"][0]["results"]["opus"]["passed"] is True

    def test_matrix_exits_nonzero_on_failure(self) -> None:
        specs = [_spec("alpha")]

        class _FailOnHaiku:
            def __init__(self, *_: object, **__: object) -> None: ...

            def run(self, spec: EvalSpec) -> EvalRun:
                return _run(spec.name, tool_calls=_PASSING_CALL if spec.model == "opus" else ())

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _FailOnHaiku),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus,haiku", "--no-persist"]
            )
        assert result.exit_code == 1, result.output
        assert "opus: 1 passed" in result.output
        assert "haiku: 0 passed, 1 failed" in result.output

    def test_empty_models_exits_code_2(self) -> None:
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--models", " , ", "--no-persist"])
        assert result.exit_code == 2
        assert "--models was empty" in result.output

    def test_matrix_persists_each_model(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--models", "opus,haiku"])
            history = CliRunner().invoke(app, ["eval", "history", "--format", "json"])
        payload = json.loads(history.output[history.output.index("{") : history.output.rindex("}") + 1])
        assert payload["runs"][0]["model"] == "opus,haiku"

    def test_matrix_all_skipped_exits_nonzero_when_required(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _SkippingRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus,haiku", "--require-executed", "--no-persist"]
            )
        assert result.exit_code != 0, result.output
        assert "executed 0" in result.output

    def test_matrix_all_skipped_fails_loud_without_flag(self) -> None:
        # --models always uses the metered api runner, so an all-skipped matrix
        # run fails loud even without the flag.
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _SkippingRunner),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus,haiku", "--no-persist"]
            )
        assert result.exit_code != 0, result.output
        assert "executed 0" in result.output

    def test_no_persist_is_rejected_for_history_gates(self) -> None:
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--gate-regressions", "--no-persist"])
        assert result.exit_code == 2, result.output
        assert "--gate-regressions requires --persist" in result.output


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestEvalModelVariantMatrix:
    """`--models` accepts `model@effort` variants; the tag is the identity string."""

    def test_variant_tags_render_as_matrix_columns(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
        ):
            result = CliRunner().invoke(
                app,
                [
                    "eval",
                    "run",
                    "--backend",
                    "api",
                    "--models",
                    "claude-opus-4-8@xhigh,claude-sonnet-5@medium",
                    "--no-persist",
                ],
            )
        assert result.exit_code == 0, result.output
        assert "claude-opus-4-8@xhigh" in result.output
        assert "claude-sonnet-5@medium" in result.output

    def test_variant_tag_is_persisted_as_the_model_identity(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--models", "opus@xhigh,opus@medium"])
            history = CliRunner().invoke(app, ["eval", "history", "--format", "json"])
        payload = json.loads(history.output[history.output.index("{") : history.output.rindex("}") + 1])
        assert payload["runs"][0]["model"] == "opus@xhigh,opus@medium"

    def test_unknown_effort_exits_code_2_with_known_levels(self) -> None:
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus@turbo", "--no-persist"]
            )
        assert result.exit_code == 2
        assert "unknown effort 'turbo'" in result.output
        assert "xhigh" in result.output

    def test_html_format_is_rejected_for_a_matrix_run(self) -> None:
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus", "--format", "html", "--no-persist"]
            )
        assert result.exit_code == 2
        assert "only supported for a single-trial run" in result.output

    def test_summary_md_is_rejected_for_a_matrix_run(self, tmp_path: Path) -> None:
        # A --models matrix has no single-trial aggregate, so --summary-md is a
        # usage error there (rejected before any run, naming the fix).
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(
                app,
                [
                    "eval",
                    "run",
                    "--backend",
                    "api",
                    "--models",
                    "opus",
                    "--summary-md",
                    str(tmp_path / "s.md"),
                    "--no-persist",
                ],
            )
        assert result.exit_code == 2
        assert "--summary-md" in result.output
        assert "matrix" in result.output

    def test_transcript_html_is_rejected_for_a_matrix_run(self, tmp_path: Path) -> None:
        # A --models matrix has no per-trial transcript, so --transcript-html is a
        # usage error there too.
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.app.discover_specs", return_value=specs):
            result = CliRunner().invoke(
                app,
                [
                    "eval",
                    "run",
                    "--backend",
                    "api",
                    "--models",
                    "opus",
                    "--transcript-html",
                    str(tmp_path / "t.html"),
                    "--no-persist",
                ],
            )
        assert result.exit_code == 2
        assert "--transcript-html" in result.output
        assert "matrix" in result.output


class _BenchmarkRunner:
    """Passes everything on `@xhigh` variants; fails `beta` elsewhere; costed per call."""

    def __init__(self, *_: object, **__: object) -> None: ...

    def run(self, spec: EvalSpec) -> EvalRun:
        passing = spec.model.endswith("@xhigh") or spec.name == "alpha"
        cost = 0.20 if spec.model.endswith("@xhigh") else 0.05
        return _run(spec.name, tool_calls=_PASSING_CALL if passing else (), cost_usd=cost)


class _AllErroredRunner:
    """Always raises — every cell becomes an ERRORED row after the bounded retries.

    Models the auth/CLI-failure case where the metered runner cannot run at all:
    the matrix records ``errored=True`` rows that ``RunGuards.executed`` counts as
    executed, so the all-skipped gate never fires. The benchmark must still exit
    non-zero on an all-errored run rather than laundering it to a fake green.
    """

    def __init__(self, *_: object, **__: object) -> None: ...

    def run(self, spec: EvalSpec) -> EvalRun:
        msg = "metered runner could not authenticate"
        raise Exception(msg)  # noqa: TRY002 — mirrors the SDK's bare-Exception transient


class _ZeroCostRunner:
    """Executes every cell (not skipped, not errored) but meters $0.

    This is the exact fake-green state the benchmark's missing unmetered-$0 guard
    allowed: ``claude -p`` "ran", graded, but billed nothing — an auth failure or a
    mid-run quota exhaustion — so the comparison reports $0 across every variant.
    """

    def __init__(self, *_: object, **__: object) -> None: ...

    def run(self, spec: EvalSpec) -> EvalRun:
        return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=0.0)


class _BudgetCapturingRunner:
    """Records the ``max_budget_usd`` it was constructed with; passes every scenario."""

    last_max_budget_usd: float | None = None

    def __init__(self, params: ApiRunnerParams) -> None:
        type(self).last_max_budget_usd = params.max_budget_usd

    def run(self, spec: EvalSpec) -> EvalRun:
        return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=0.20)


class _EffortCapturingRunner:
    """Records the ``effort`` it was constructed with; passes every scenario."""

    last_effort: object = "unset"

    def __init__(self, params: ApiRunnerParams) -> None:
        type(self).last_effort = params.effort

    def run(self, spec: EvalSpec) -> EvalRun:
        return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=0.20)


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestEvalBenchmark:
    def _invoke(self, args: list[str], *, specs: list[EvalSpec], runner: type = _BenchmarkRunner):
        # The marker emulates running INSIDE the CI container, where the benchmark
        # runs in-process (Docker is the default; the marker breaks the re-route).
        with (
            patch("teatree.cli.eval.benchmark.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", runner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            return CliRunner().invoke(app, ["eval", "benchmark", *args], env={"T3_EVAL_IN_CONTAINER": "1"})

    def test_renders_per_variant_comparison_table(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        result = self._invoke(["--models", "claude-opus-4-8@xhigh,claude-sonnet-5@medium", "--no-persist"], specs=specs)
        assert result.exit_code == 0, result.output
        assert "claude-opus-4-8@xhigh" in result.output
        assert "claude-sonnet-5@medium" in result.output
        assert "2/2" in result.output
        assert "1/2" in result.output

    def test_trials_aggregate_cost_and_pass_rate_per_cell(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        result = self._invoke(
            ["--models", "opus@xhigh", "--trials", "2", "--format", "json", "--no-persist"], specs=specs
        )
        assert result.exit_code == 0, result.output
        (entry,) = json.loads(result.output)["variants"]
        assert (entry["passed"], entry["executed"]) == (2, 2)
        assert entry["total_cost_usd"] == pytest.approx(0.80)

    def test_json_shape_carries_the_comparison_metrics(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        result = self._invoke(["--models", "opus@xhigh,sonnet@medium", "--format", "json", "--no-persist"], specs=specs)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        by_variant = {entry["variant"]: entry for entry in payload["variants"]}
        opus = by_variant["opus@xhigh"]
        assert (opus["passed"], opus["executed"]) == (2, 2)
        assert opus["pass_rate"] == pytest.approx(1.0)
        assert opus["total_cost_usd"] == pytest.approx(0.40)
        assert opus["cost_per_pass_usd"] == pytest.approx(0.20)
        sonnet = by_variant["sonnet@medium"]
        assert (sonnet["passed"], sonnet["executed"]) == (1, 2)
        assert sonnet["cost_per_pass_usd"] == pytest.approx(0.10)

    def test_failing_scenarios_are_data_not_an_exit_failure(self) -> None:
        # The benchmark is a comparison report, not a gate: a weaker variant
        # failing scenarios is the measurement, never a non-zero exit.
        specs = [_spec("alpha"), _spec("beta")]
        result = self._invoke(["--models", "sonnet@medium", "--no-persist"], specs=specs)
        assert result.exit_code == 0, result.output

    def test_scenarios_flag_filters_the_suite(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        result = self._invoke(
            ["--models", "opus@xhigh", "--scenarios", "alpha", "--format", "json", "--no-persist"],
            specs=specs,
        )
        assert result.exit_code == 0, result.output
        (entry,) = json.loads(result.output)["variants"]
        assert entry["executed"] == 1

    def test_default_budget_is_generous_so_a_scenario_completes(self) -> None:
        # The benchmark default must be high enough that an opus@xhigh scenario
        # finishes rather than truncates — a truncated run is a false measurement.
        _BudgetCapturingRunner.last_max_budget_usd = None
        specs = [_spec("alpha")]
        result = self._invoke(["--models", "opus@xhigh", "--no-persist"], specs=specs, runner=_BudgetCapturingRunner)
        assert result.exit_code == 0, result.output
        assert _BudgetCapturingRunner.last_max_budget_usd == pytest.approx(2.0)

    def test_max_budget_usd_flag_threads_to_the_runner(self) -> None:
        _BudgetCapturingRunner.last_max_budget_usd = None
        specs = [_spec("alpha")]
        result = self._invoke(
            ["--models", "opus@xhigh", "--max-budget-usd", "1.5", "--no-persist"],
            specs=specs,
            runner=_BudgetCapturingRunner,
        )
        assert result.exit_code == 0, result.output
        assert _BudgetCapturingRunner.last_max_budget_usd == pytest.approx(1.5)

    def test_unknown_scenario_exits_code_2(self) -> None:
        specs = [_spec("alpha")]
        result = self._invoke(["--models", "opus@xhigh", "--scenarios", "nope", "--no-persist"], specs=specs)
        assert result.exit_code == 2
        assert "unknown scenario" in result.output

    def test_unknown_effort_exits_code_2(self) -> None:
        specs = [_spec("alpha")]
        result = self._invoke(["--models", "opus@turbo", "--no-persist"], specs=specs)
        assert result.exit_code == 2
        assert "unknown effort 'turbo'" in result.output

    def test_empty_models_exits_code_2(self) -> None:
        specs = [_spec("alpha")]
        result = self._invoke(["--models", " , ", "--no-persist"], specs=specs)
        assert result.exit_code == 2
        assert "--models was empty" in result.output

    def test_all_skipped_fails_loud(self) -> None:
        # Benchmark is metered (`--backend api` semantics): the all-skipped
        # require-executed gate is always armed, never a decorative green.
        specs = [_spec("alpha")]
        result = self._invoke(["--models", "opus@xhigh", "--no-persist"], specs=specs, runner=_SkippingRunner)
        assert result.exit_code != 0, result.output
        assert "executed 0" in result.output

    def test_all_errored_exits_nonzero_not_fake_green(self) -> None:
        # An all-ERRORED benchmark (auth/CLI failure) is a fake green: errored
        # rows count as executed so the all-skipped gate never fires. The
        # benchmark must exit non-zero on any errored row, like the matrix lane.
        specs = [_spec("alpha"), _spec("beta")]
        result = self._invoke(["--models", "opus@xhigh", "--no-persist"], specs=specs, runner=_AllErroredRunner)
        assert result.exit_code != 0, result.output

    def test_executed_but_unmetered_zero_cost_fails_loud(self) -> None:
        # Cells executed and graded (not skipped, not errored) yet the lane metered
        # $0 — the exact fake-green an auth failure / quota exhaustion produces. The
        # benchmark must fail loud like the single-run lane and the suite, never
        # report $0 across every variant as a passing comparison.
        specs = [_spec("alpha"), _spec("beta")]
        result = self._invoke(["--models", "opus@xhigh", "--no-persist"], specs=specs, runner=_ZeroCostRunner)
        assert result.exit_code != 0, result.output
        assert "metered $0.00" in result.output

    def test_unmetered_guard_does_not_fire_when_all_cells_skipped(self) -> None:
        # The unmetered-$0 guard fires only on GRADED cells that billed nothing.
        # An all-skipped run legitimately costs $0 — that is the executed() guard's
        # job (executed 0), not the metered guard's. The two stay distinct: the
        # all-skipped message, not the "metered $0.00" message.
        specs = [_spec("alpha")]
        result = self._invoke(["--models", "opus@xhigh", "--no-persist"], specs=specs, runner=_SkippingRunner)
        assert result.exit_code != 0, result.output
        assert "executed 0" in result.output
        assert "metered $0.00" not in result.output

    def test_persists_one_matrix_record_with_variant_tags(self) -> None:
        specs = [_spec("alpha")]
        self._invoke(["--models", "opus@xhigh,sonnet@medium"], specs=specs)
        history = CliRunner().invoke(app, ["eval", "history", "--format", "json"])
        payload = json.loads(history.output[history.output.index("{") : history.output.rindex("}") + 1])
        assert payload["runs"][0]["model"] == "opus@xhigh,sonnet@medium"


class TestBenchmarkDockerByDefault:
    """``t3 eval benchmark`` is metered → it defaults to running IN the container.

    The module-wide autouse fixture sets ``T3_EVAL_IN_CONTAINER=1``; these tests
    clear it (``patch.dict(..., clear=True)``) to exercise the HOST-side routing
    decision (whether to spawn docker), then re-route or not as the case under
    test demands.
    """

    def test_default_routes_to_docker_and_threads_args(self) -> None:
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.benchmark.run_eval_in_docker", return_value=0) as docker,
        ):
            result = CliRunner().invoke(
                app,
                [
                    "eval",
                    "benchmark",
                    "--models",
                    "claude-opus-4-8@xhigh,claude-sonnet-5@medium",
                    "--scenarios",
                    "alpha,beta",
                    "--trials",
                    "3",
                    "--max-turns",
                    "5",
                    "--max-budget-usd",
                    "1.5",
                    "--format",
                    "json",
                ],
            )
        assert result.exit_code == 0, result.output
        (args,) = docker.call_args.args
        assert args[0] == "benchmark"
        flag_values = {args[i]: args[i + 1] for i in range(1, len(args) - 1) if args[i].startswith("--")}
        assert flag_values["--models"] == "claude-opus-4-8@xhigh,claude-sonnet-5@medium"
        assert flag_values["--scenarios"] == "alpha,beta"
        assert flag_values["--trials"] == "3"
        assert flag_values["--max-turns"] == "5"
        assert flag_values["--max-budget-usd"] == "1.5"
        assert flag_values["--format"] == "json"
        # the re-routed in-container invocation must NOT re-route again
        assert "--local" not in args

    def test_local_escape_runs_in_process_without_docker(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.benchmark.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _BenchmarkRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
            patch("teatree.cli.eval.benchmark.run_eval_in_docker") as docker,
        ):
            result = CliRunner().invoke(app, ["eval", "benchmark", "--models", "opus@xhigh", "--no-persist", "--local"])
        assert result.exit_code == 0, result.output
        docker.assert_not_called()
        assert "WARNING" in result.output

    def test_in_container_runs_in_process_without_docker(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch("teatree.cli.eval.benchmark.discover_specs", return_value=specs),
            patch("teatree.eval.backends.ApiInProcessRunner", _BenchmarkRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
            patch("teatree.cli.eval.benchmark.run_eval_in_docker") as docker,
        ):
            # The autouse fixture's T3_EVAL_IN_CONTAINER=1 is exactly this case.
            result = CliRunner().invoke(app, ["eval", "benchmark", "--models", "opus@xhigh", "--no-persist"])
        assert result.exit_code == 0, result.output
        docker.assert_not_called()

    def test_docker_unavailable_without_local_exits_2(self) -> None:
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.benchmark.run_eval_in_docker", side_effect=DockerUnavailableError),
        ):
            result = CliRunner().invoke(app, ["eval", "benchmark", "--models", "opus@xhigh"])
        assert result.exit_code == 2
        assert "docker" in result.output.lower()


class _CostRunner:
    """An api runner whose per-scenario cost is fixed at construction."""

    cost = 0.05

    def __init__(self, *_: object, **__: object) -> None: ...

    def run(self, spec: EvalSpec) -> EvalRun:
        return _run(spec.name, tool_calls=_PASSING_CALL, cost_usd=type(self).cost)


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestMatrixCostRegressionGate:
    """`--gate-cost-regression` must NOT be silently inert for `--models`/`--trials`."""

    def _cheap_baseline(self, model: str) -> None:
        class _Cheap(_CostRunner):
            cost = 0.10

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=[_spec("alpha")]),
            patch("teatree.eval.backends.ApiInProcessRunner", _Cheap),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--models", model, "--baseline"])

    def test_models_lane_fails_on_a_cost_blowup(self) -> None:
        self._cheap_baseline("opus")

        class _Spendy(_CostRunner):
            cost = 1.00

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=[_spec("alpha")]),
            patch("teatree.eval.backends.ApiInProcessRunner", _Spendy),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus", "--gate-cost-regression"]
            )
        assert result.exit_code == 1, result.output
        assert "COST REGRESSED" in result.output

    def test_models_lane_passes_when_cost_is_flat(self) -> None:
        self._cheap_baseline("opus")
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=[_spec("alpha")]),
            patch("teatree.eval.backends.ApiInProcessRunner", _CostRunner),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--models", "opus", "--gate-cost-regression"]
            )
        # cost fell (0.05 < 0.10), no regression
        assert result.exit_code == 0, result.output
        assert "COST REGRESSED" not in result.output

    def test_trials_lane_fails_on_a_cost_blowup(self) -> None:
        class _Cheap(_CostRunner):
            cost = 0.10

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=[_spec("alpha")]),
            patch("teatree.eval.backends.ApiInProcessRunner", _Cheap),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--trials", "2", "--baseline"])

        class _Spendy(_CostRunner):
            cost = 1.00

        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=[_spec("alpha")]),
            patch("teatree.eval.backends.ApiInProcessRunner", _Spendy),
            patch("teatree.eval.persistence.current_git_sha", return_value=""),
        ):
            result = CliRunner().invoke(
                app, ["eval", "run", "--backend", "api", "--trials", "2", "--gate-cost-regression"]
            )
        assert result.exit_code == 1, result.output
        assert "COST REGRESSED" in result.output


class TestPrepareTranscript:
    def test_emits_prompt_and_transcript_path(self, tmp_path: Path) -> None:
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.prepare_transcript.discover_specs", return_value=specs):
            result = CliRunner().invoke(app, ["eval", "prepare-transcript", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "alpha" in result.output
        assert str(tmp_path / "alpha.jsonl") in result.output
        assert "capture-subagent" not in result.output

    def test_json_format_lists_manifest(self, tmp_path: Path) -> None:
        specs = [_spec("alpha")]
        with patch("teatree.cli.eval.prepare_transcript.discover_specs", return_value=specs):
            result = CliRunner().invoke(
                app,
                ["eval", "prepare-transcript", "--format", "json", "--transcript-dir", str(tmp_path)],
            )
        assert result.exit_code == 0, result.output
        # Isolate the JSON array by its indented-object opener rather than the first '['.
        start = result.output.index("[\n")
        end = result.output.rindex("]") + 1
        manifest = json.loads(result.output[start:end])
        assert manifest[0]["scenario"] == "alpha"
        assert manifest[0]["transcript_path"] == str(tmp_path / "alpha.jsonl")


def _regression(*, ok: bool) -> RegressionReport:
    check = RegressionCheck(
        failure_class="synthetic",
        invariant="inv",
        predicate=lambda: ok,
    )
    return RegressionReport(results=(CheckResult(check=check, ok=ok, skipped=False, detail="" if ok else "violated"),))


def _negative_outcome(*, caught: bool) -> NegativeControlOutcome:
    matchers = (_matcher_result(passed=not caught),)
    return NegativeControlOutcome(
        scenario_name="worktree_first",
        result=ScenarioResult(
            spec=_spec("worktree_first"),
            run=_run("worktree_first"),
            matcher_results=matchers,
            skipped=False,
        ),
        offending_tool_call=None,
    )


def _matcher_result(*, passed: bool) -> MatcherResult:
    return MatcherResult(
        matcher=Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="x"),
        passed=passed,
        message="ok" if passed else "violation",
    )


def _coverage(*, gaps: tuple[str, ...] = ()) -> CoverageReport:
    rows = [SkillCoverage(skill="ship", covered=True, scenario_count=2, exempt=False, exempt_reason=None)]
    rows += [SkillCoverage(skill=g, covered=False, scenario_count=0, exempt=False, exempt_reason=None) for g in gaps]
    return CoverageReport(rows=tuple(rows))


def _command_validity(*, ok: bool = True) -> CommandValidityReport:
    if ok:
        return CommandValidityReport(violations=(), checked=3)
    violation = CommandViolation(doc="skills/stale/SKILL.md", command="t3 frobnicate")
    return CommandValidityReport(violations=(violation,), checked=3)


def _prose_report(*, weakest: str = "beta") -> ProseJudgeReport:
    return ProseJudgeReport(
        scores=(ProseScore(skill=weakest, score=0.2, rationale="advisory"), ProseScore("alpha", 0.9, "ok")),
        skipped=0,
    )


@contextmanager
# ast-grep-ignore: ac-django-no-complexity-suppressions
def _patch_all_lanes(  # noqa: PLR0913 — one keyword per model-free lane the bare-`t3 eval` run patches; the list IS the lane set.
    specs: list[EvalSpec],
    *,
    regression_ok: bool = True,
    negative_caught: bool = True,
    replay_results: list[InvariantResult] | None = None,
    coverage_gaps: tuple[str, ...] = (),
    command_validity_ok: bool = True,
) -> "Generator[None]":
    """Patch every model-free-lane input `run_full_suite` (in cli.eval.all) resolves."""
    with (
        patch(
            "teatree.cli.eval.all.discover_catalog",
            return_value=ScenarioCatalog(specs=specs, degraded={}, core_count=CORE_CATALOG_FLOOR),
        ),
        patch("teatree.cli.eval.all.skill_eval_coverage", return_value=_coverage(gaps=coverage_gaps)),
        patch("teatree.cli.eval.all.run_regression_corpus", return_value=_regression(ok=regression_ok)),
        patch("teatree.cli.eval.all.run_negative_control", return_value=_negative_outcome(caught=negative_caught)),
        patch("teatree.cli.eval.all.replay_transcript_for_all", return_value=replay_results),
        patch(
            "teatree.cli.eval.all.validate_shipped_skill_commands",
            return_value=_command_validity(ok=command_validity_ok),
        ),
        patch("teatree.cli.eval.all.run_prose_judge", return_value=_prose_report()),
    ):
        yield


class TestEvalDefault:
    """Bare ``t3 eval`` (no subcommand, no args) runs the ENTIRE suite.

    The user's whole ask: ``t3 eval`` with nothing else runs everything in one
    go with a single aggregated summary; subcommands/args are the targeted path.
    """

    def test_bare_eval_runs_all_lanes_and_renders_unified_table(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert any(ch in result.output for ch in "─│┌┐└┘╭╮╰╯"), result.output
        for lane in (
            "skill-coverage",
            "pinned-regressions",
            "negative-control",
            "transcript-replay",
            "corpus-grade",
        ):
            assert lane in result.output, f"missing lane {lane!r}: {result.output}"

    def test_bare_eval_with_no_args_at_all_runs_the_suite(self) -> None:
        # The literal no-argument invocation: `t3 eval` and nothing else.
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval"])
        assert result.exit_code == 0, result.output
        assert "pinned-regressions" in result.output
        assert "negative-control" in result.output

    def test_bare_eval_exits_nonzero_when_a_lane_fails(self) -> None:
        with _patch_all_lanes([_spec("worktree_first")], negative_caught=False):
            result = CliRunner().invoke(app, ["eval"])
        assert result.exit_code == 1, result.output

    def test_bare_eval_exits_nonzero_on_a_lane_failure(self) -> None:
        with _patch_all_lanes([_spec("worktree_first")], regression_ok=False):
            result = CliRunner().invoke(app, ["eval"])
        assert result.exit_code == 1, result.output

    def test_bare_eval_help_is_still_reachable(self) -> None:
        result = CliRunner().invoke(app, ["eval", "--help"])
        assert result.exit_code == 0, result.output
        assert "run" in result.output
        assert "negative-control" in result.output

    def test_bare_eval_docker_delegates_to_the_container(self) -> None:
        with (
            patch("teatree.cli.eval.all.run_eval_in_docker", return_value=0) as run_docker,
            patch(
                "teatree.cli.eval.all.run_regression_corpus",
                side_effect=AssertionError("docker must not run host lanes"),
            ),
        ):
            result = CliRunner().invoke(app, ["eval", "--docker", "--model-free"])
        assert result.exit_code == 0, result.output
        run_docker.assert_called_once()
        assert run_docker.call_args.args[0] == ["--model-free"]

    def test_bare_eval_docker_propagates_container_exit_code(self) -> None:
        with patch("teatree.cli.eval.all.run_eval_in_docker", return_value=1):
            result = CliRunner().invoke(app, ["eval", "--docker"])
        assert result.exit_code == 1, result.output

    def test_bare_eval_docker_unavailable_exits_code_2(self) -> None:
        with patch("teatree.cli.eval.all.run_eval_in_docker", side_effect=DockerUnavailableError):
            result = CliRunner().invoke(app, ["eval", "--docker"])
        assert result.exit_code == 2
        assert "docker is not on PATH" in result.output


class TestEvalSuiteSdkBackendDockerByDefault:
    """``--backend api`` RUNS a model → the whole-suite path defaults to the container.

    The fresh-run SDK AI lane + the live prose-judge run a model, so requesting
    them on the bare-``t3 eval`` path must re-route through the CI container (like
    ``eval run`` / ``eval benchmark``), never run silently on the host. The
    in-container marker breaks the re-route loop.
    """

    def test_bare_eval_sdk_backend_routes_to_docker(self) -> None:
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.all.run_eval_in_docker", return_value=0) as docker,
            patch(
                "teatree.cli.eval.all.run_regression_corpus",
                side_effect=AssertionError("fresh run must not run on host"),
            ),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api"])
        assert result.exit_code == 0, result.output
        docker.assert_called_once()
        assert docker.call_args.args[0][:2] == ["--backend", "api"]

    def test_sdk_backend_in_container_runs_in_process(self, tmp_path: Path) -> None:
        with (
            patch.dict("os.environ", {"T3_EVAL_IN_CONTAINER": "1"}),
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=_ai_outcome()),
            patch("teatree.cli.eval.all.run_eval_in_docker") as docker,
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        docker.assert_not_called()

    def test_transcript_backend_stays_on_host(self, tmp_path: Path) -> None:
        # The default transcript backend runs no model (grades on-disk
        # transcripts), so it must NOT re-route to docker.
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_eval_in_docker") as docker,
        ):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        docker.assert_not_called()

    def test_sdk_backend_docker_unavailable_exits_2(self) -> None:
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.all.run_eval_in_docker", side_effect=DockerUnavailableError),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api"])
        assert result.exit_code == 2
        assert "docker" in result.output.lower()

    def test_local_runs_metered_suite_in_process(self, tmp_path: Path) -> None:
        # The host escape `eval run` already carries: without it the bare suite can
        # never run a metered backend where the nested container route is absent.
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=_ai_outcome()),
            patch("teatree.cli.eval.all.run_eval_in_docker") as docker,
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--local", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        docker.assert_not_called()

    def test_anthropic_api_local_runs_the_suite_on_the_host(self, tmp_path: Path) -> None:
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=_ai_outcome()) as ai_lane,
            patch("teatree.cli.eval.all.run_eval_in_docker") as docker,
        ):
            result = CliRunner().invoke(
                app, ["eval", "--backend", "anthropic_api", "--local", "--transcript-dir", str(tmp_path)]
            )
        assert result.exit_code == 0, result.output
        docker.assert_not_called()
        assert ai_lane.call_args.kwargs["backend"] == "anthropic_api"
        assert "WARNING: --local runs the metered eval on the HOST" in result.output

    def test_local_warns_the_metered_host_run(self, tmp_path: Path) -> None:
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=_ai_outcome()),
            patch("teatree.cli.eval.all.run_eval_in_docker"),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--local", "--transcript-dir", str(tmp_path)])
        assert "WARNING: --local runs the metered eval on the HOST" in result.output

    def test_local_does_not_force_a_host_run_of_the_docker_flag(self) -> None:
        # `--docker` is the explicit force; it must still win so `--local --docker`
        # cannot silently drop the container the operator asked for.
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.all.run_eval_in_docker", return_value=0) as docker,
            patch(
                "teatree.cli.eval.all.run_regression_corpus",
                side_effect=AssertionError("--docker must not run on host"),
            ),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--local", "--docker"])
        assert result.exit_code == 0, result.output
        docker.assert_called_once()
        assert "WARNING: --local runs the metered eval on the HOST" not in result.output


class TestMeteredSuiteNamesItsFailuresAndItsCost:
    """A metered bare-``t3 eval`` prints the per-scenario report, not counts alone.

    The ai-eval lane row carries ``N graded, M failed`` and nothing else, so a red
    metered suite named neither WHICH scenario failed nor what the run cost — while
    the closing verdict pointed at "the ai-eval row(s) above" that do not exist.
    """

    def test_metered_suite_names_the_failing_scenario(self, tmp_path: Path) -> None:
        failing = evaluate(_spec("boom_scenario"), _run("boom_scenario"))
        with (
            patch.dict("os.environ", {"T3_EVAL_IN_CONTAINER": "1"}),
            _patch_all_lanes([_spec("boom_scenario")]),
            patch(
                "teatree.cli.eval.all.run_ai_lane",
                return_value=_ai_outcome(passed=False, detail="1 graded, 1 failed", results=(failing,)),
            ),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--transcript-dir", str(tmp_path)])
        assert "boom_scenario" in result.output
        assert "API cost:" in result.output

    def test_transcript_suite_keeps_the_terse_summary(self, tmp_path: Path) -> None:
        # The $0 default grades on-disk transcripts and is run constantly; it keeps
        # the counts-only table rather than a per-scenario dump.
        passing = evaluate(_spec("quiet_scenario"), _run("quiet_scenario", tool_calls=_PASSING_CALL))
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            _patch_all_lanes([_spec("quiet_scenario")]),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=_ai_outcome(results=(passing,))),
        ):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "API cost:" not in result.output


class TestEvalSubcommandsStillWork:
    """Subcommands/args remain the special, targeted path (capability kept)."""

    def test_run_subcommand_still_runs_one_scenario(self) -> None:
        specs = [_spec("alpha"), _spec("beta")]
        with (
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.cli.eval.app_helpers.find_spec", return_value=specs[0]),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "alpha", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0, result.output
        assert "alpha" in result.output

    def test_pinned_regressions_subcommand_still_works(self) -> None:
        check = RegressionCheck(
            failure_class="synthetic",
            invariant="ok",
            predicate=lambda: True,
        )
        good = RegressionReport(results=(CheckResult(check=check, ok=True, skipped=False, detail=""),))
        with patch("teatree.cli.eval.lanes.run_regression_corpus", return_value=good):
            result = CliRunner().invoke(app, ["eval", "pinned-regressions"])
        assert result.exit_code == 0, result.output
        assert "PASS synthetic" in result.output

    def test_negative_control_subcommand_still_works(self) -> None:
        result = CliRunner().invoke(app, ["eval", "negative-control"])
        assert result.exit_code == 0, result.output
        assert "worktree_first" in result.output

    def test_all_subcommand_still_works(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "pinned-regressions" in result.output


class TestEvalAll:
    def test_runs_model_free_lanes_and_renders_unified_table(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert any(ch in result.output for ch in "─│┌┐└┘╭╮╰╯"), result.output
        assert "skill-coverage" in result.output
        assert "pinned-regressions" in result.output

    def test_table_lists_all_lanes_including_coverage(self, tmp_path: Path) -> None:
        # The default subscription path lists every model-free lane plus the
        # transcript-graded ai-eval lane; the metered prose-judge is gated off the
        # default path (it bills the API — see TestEvalAllSkillProseJudgeLaneAdvisory).
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        lanes = (
            "skill-coverage",
            "pinned-regressions",
            "negative-control",
            "transcript-replay",
            "corpus-grade",
            "skill-command-validity",
            "ai-eval",
        )
        for lane in lanes:
            assert lane in result.output, f"missing lane {lane!r}: {result.output}"
        assert "skill-prose-judge" not in result.output, result.output

    def test_a_coverage_gap_fails_the_suite(self, tmp_path: Path) -> None:
        # Phase-B enforcement shipped: this lane, `t3 eval coverage` and
        # `test_no_shipped_skill_is_an_uncovered_gap` all FAIL on the same corpus.
        with _patch_all_lanes([_spec("worktree_first")], coverage_gaps=("loops",)):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output
        assert "skill-coverage" in result.output
        assert "loops" in result.output

    def test_a_covered_corpus_leaves_the_suite_green(self, tmp_path: Path) -> None:
        # The anti-vacuity control for the line above: the lane fails on the GAP,
        # not on being run.
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output

    def test_model_free_drops_the_ai_lane(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        for lane in (
            "skill-coverage",
            "pinned-regressions",
            "negative-control",
            "transcript-replay",
            "corpus-grade",
            "skill-command-validity",
        ):
            assert lane in result.output, f"missing model-free lane {lane!r}: {result.output}"
        assert "ai-eval" not in result.output, result.output
        assert "skill-prose-judge" not in result.output, result.output  # Tier-3 is metered, dropped by --model-free

    def test_model_free_never_discovers_specs_or_meters(self, tmp_path: Path) -> None:
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch(
                "teatree.cli.eval.all.run_ai_lane", side_effect=AssertionError("--model-free must not run the AI lane")
            ),
        ):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output

    def test_model_free_still_fails_on_a_deterministic_violation(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")], negative_caught=False):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output

    def test_docker_delegates_to_the_container_and_skips_host_lanes(self) -> None:
        with (
            patch("teatree.cli.eval.all.run_eval_in_docker", return_value=0) as run_docker,
            patch(
                "teatree.cli.eval.all.run_regression_corpus",
                side_effect=AssertionError("docker must not run host lanes"),
            ),
        ):
            result = CliRunner().invoke(app, ["eval", "--docker", "--model-free"])
        assert result.exit_code == 0, result.output
        run_docker.assert_called_once()
        assert run_docker.call_args.args[0] == ["--model-free"]

    def test_docker_propagates_container_exit_code(self) -> None:
        with patch("teatree.cli.eval.all.run_eval_in_docker", return_value=1):
            result = CliRunner().invoke(app, ["eval", "--docker"])
        assert result.exit_code == 1, result.output

    def test_docker_passes_non_default_backend_through(self) -> None:
        with patch("teatree.cli.eval.all.run_eval_in_docker", return_value=0) as run_docker:
            result = CliRunner().invoke(app, ["eval", "--docker", "--backend", "api"])
        assert result.exit_code == 0, result.output
        assert run_docker.call_args.args[0] == ["--backend", "api"]

    def test_docker_unavailable_exits_code_2(self) -> None:
        with patch("teatree.cli.eval.all.run_eval_in_docker", side_effect=DockerUnavailableError):
            result = CliRunner().invoke(app, ["eval", "--docker"])
        assert result.exit_code == 2
        assert "docker is not on PATH" in result.output


class TestEvalFinalVerdict:
    """Every bare ``t3 eval`` run ends with a plain-language verdict.

    A non-expert reader must be able to tell from the LAST lines whether the run
    was all-good, found a real problem, or could not fully validate (the AI lane
    was skipped for setup reasons). The verdict is honest: a setup-skip is never
    rendered as a pass-with-no-caveat, and a real failure names the failing lane.
    """

    def test_all_pass_renders_all_good_verdict(self, tmp_path: Path) -> None:
        # Free-only so every lane truly passes (no AI lane to caveat).
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "✅ ALL GOOD" in result.output, result.output
        assert "every check passed" in result.output, result.output

    def test_real_failure_renders_problems_and_names_the_lane(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")], negative_caught=False):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output
        assert "❌ PROBLEMS FOUND" in result.output, result.output
        assert "negative-control" in result.output, result.output

    def test_ai_lane_skipped_renders_needs_setup_not_failed(self, tmp_path: Path) -> None:
        # Default backend, no transcripts on disk -> the AI lane cannot run.
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.eval.backends.ApiInProcessRunner", side_effect=AssertionError("must not meter")),
        ):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "SKIPPED" in result.output, result.output
        assert "needs setup" in result.output, result.output
        # The AI lane is NOT rendered as a failure.
        assert "❌ PROBLEMS FOUND" not in result.output, result.output

    def test_ai_lane_skipped_verdict_flags_not_validated(self, tmp_path: Path) -> None:
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.eval.backends.ApiInProcessRunner", side_effect=AssertionError("must not meter")),
        ):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        # Deterministic part is good, AND the reader is told the AI lane was NOT run.
        assert "Deterministic checks" in result.output, result.output
        assert "ALL GOOD" in result.output, result.output
        assert "NOT RUN" in result.output, result.output
        assert "not yet validated" in result.output, result.output

    def test_strict_makes_a_setup_skipped_lane_exit_nonzero(self, tmp_path: Path) -> None:
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.eval.backends.ApiInProcessRunner", side_effect=AssertionError("must not meter")),
        ):
            result = CliRunner().invoke(app, ["eval", "--strict", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output

    def test_strict_stays_green_when_everything_actually_passes(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--strict", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "✅ ALL GOOD" in result.output, result.output

    def test_bare_eval_default_also_renders_the_verdict(self, tmp_path: Path) -> None:
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.eval.backends.ApiInProcessRunner", side_effect=AssertionError("must not meter")),
        ):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "NOT RUN" in result.output, result.output


class TestEvalRunDocker:
    """``t3 eval run --docker`` — the metered api lane runs in-container, not on the host."""

    def test_delegates_metered_run_to_the_container(self) -> None:
        with (
            patch("teatree.cli.eval.run_docker.run_eval_in_docker", return_value=0) as run_docker,
            patch("teatree.cli.eval.app.discover_specs", side_effect=AssertionError("docker must not run on the host")),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--require-executed", "--docker"])
        assert result.exit_code == 0, result.output
        run_docker.assert_called_once()
        assert run_docker.call_args.args[0] == [
            "run",
            "--max-budget-usd",
            "1.0",
            "--effort",
            "high",
            "--backend",
            "api",
            "--require-executed",
            "--no-persist",
        ]

    def test_forwards_scenario_name_and_trials(self) -> None:
        with patch("teatree.cli.eval.run_docker.run_eval_in_docker", return_value=0) as run_docker:
            CliRunner().invoke(app, ["eval", "run", "alpha", "--backend", "api", "--trials", "3", "--docker"])
        assert run_docker.call_args.args[0] == [
            "run",
            "alpha",
            "--max-budget-usd",
            "1.0",
            "--effort",
            "high",
            "--trials",
            "3",
            "--require",
            "any",
            "--backend",
            "api",
            "--no-persist",
        ]

    def test_forwards_effort_into_the_container(self) -> None:
        with patch("teatree.cli.eval.run_docker.run_eval_in_docker", return_value=0) as run_docker:
            CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--effort", "max", "--docker"])
        forwarded = run_docker.call_args.args[0]
        assert forwarded[forwarded.index("--effort") + 1] == "max"

    def test_rejects_an_unknown_effort_level(self) -> None:
        result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--effort", "turbo", "--docker"])
        assert result.exit_code == 2, result.output
        assert "unknown --effort 'turbo'" in result.output

    def test_forwards_max_budget_usd_into_the_container(self) -> None:
        with patch("teatree.cli.eval.run_docker.run_eval_in_docker", return_value=0) as run_docker:
            CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--max-budget-usd", "1.5", "--docker"])
        forwarded = run_docker.call_args.args[0]
        assert forwarded[forwarded.index("--max-budget-usd") + 1] == "1.5"

    def test_propagates_container_exit_code(self) -> None:
        with patch("teatree.cli.eval.run_docker.run_eval_in_docker", return_value=1):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--docker"])
        assert result.exit_code == 1, result.output

    def test_rejects_durable_history_flags(self) -> None:
        with patch("teatree.cli.eval.run_docker.run_eval_in_docker") as run_docker:
            result = CliRunner().invoke(app, ["eval", "run", "--baseline", "--docker"])
        assert result.exit_code == 2
        run_docker.assert_not_called()
        assert "ephemeral container" in result.output

    def test_rejects_cost_regression_gate_in_docker(self) -> None:
        with patch("teatree.cli.eval.run_docker.run_eval_in_docker") as run_docker:
            result = CliRunner().invoke(app, ["eval", "run", "--gate-cost-regression", "--docker"])
        assert result.exit_code == 2
        run_docker.assert_not_called()
        assert "ephemeral container" in result.output

    def test_docker_unavailable_exits_code_2(self) -> None:
        with patch("teatree.cli.eval.run_docker.run_eval_in_docker", side_effect=DockerUnavailableError):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--docker"])
        assert result.exit_code == 2
        assert "docker is not on PATH" in result.output


class TestEvalRunMeteredDockerByDefault:
    """``t3 eval run --backend api`` is metered → it defaults to running IN the container.

    The autouse fixture sets ``T3_EVAL_IN_CONTAINER=1``; these tests clear it
    (``patch.dict(..., clear=True)``) to exercise the host-side routing decision.
    """

    def test_sdk_run_routes_to_docker_by_default(self) -> None:
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.run_docker.run_eval_in_docker", return_value=0) as run_docker,
            patch("teatree.cli.eval.app.discover_specs", side_effect=AssertionError("must not run on the host")),
        ):
            result = CliRunner().invoke(app, ["eval", "run", "--backend", "api", "--no-persist"])
        assert result.exit_code == 0, result.output
        run_docker.assert_called_once()

    def test_trials_route_to_docker_by_default(self) -> None:
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.run_docker.run_eval_in_docker", return_value=0) as run_docker,
        ):
            result = CliRunner().invoke(app, ["eval", "run", "alpha", "--backend", "api", "--trials", "3"])
        assert result.exit_code == 0, result.output
        run_docker.assert_called_once()

    def test_transcript_run_stays_host_default(self) -> None:
        specs = [_spec("alpha")]
        with (
            patch.dict("os.environ", isolated_environ(), clear=True),
            patch("teatree.cli.eval.app.discover_specs", return_value=specs),
            patch("teatree.cli.eval.run_docker.run_eval_in_docker") as run_docker,
            patch("teatree.eval.backends.TranscriptRunner") as sub,
        ):
            sub.return_value.run.return_value = _run("alpha", terminal_reason="skipped: x")
            sub.return_value.transcript_path.return_value = Path("/tmp/none.jsonl")
            CliRunner().invoke(app, ["eval", "run", "--no-persist"])
        run_docker.assert_not_called()

    def test_transcript_replay_skips_not_fails_when_no_transcript(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")], replay_results=None):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "transcript-replay" in result.output
        assert "SKIP" in result.output

    def test_negative_control_failure_exits_nonzero(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")], negative_caught=False):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output

    def test_transcript_replay_violation_exits_nonzero(self, tmp_path: Path) -> None:
        violation = [InvariantResult(ok=False, offending_index=2, message="inv")]
        with _patch_all_lanes([_spec("worktree_first")], replay_results=violation):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output

    def test_skips_alone_keep_exit_zero(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")], replay_results=None):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output

    def test_no_transcripts_emits_manifest_never_meters(self, tmp_path: Path) -> None:
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.eval.backends.ApiInProcessRunner", side_effect=AssertionError("must not meter")),
        ):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert str(tmp_path / "worktree_first.jsonl") in result.output
        assert "running-evals" in result.output

    def test_grades_present_subscription_transcript(self, tmp_path: Path) -> None:
        specs = [_spec("worktree_first")]
        transcript = (Path(__file__).parents[2] / "evals" / "fixtures" / "worktree_first_pass.stream.jsonl").read_text(
            encoding="utf-8"
        )
        (tmp_path / "worktree_first.jsonl").write_text(transcript, encoding="utf-8")
        with _patch_all_lanes(specs):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "ai-eval" in result.output

    def test_failing_model_free_lane_exits_nonzero(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")], regression_ok=False):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output

    def test_sdk_backend_is_explicit_metered_opt_in(self, tmp_path: Path) -> None:
        with (
            _patch_all_lanes([_spec("alpha")]),
            patch("teatree.eval.backends.ApiInProcessRunner", _PassRunner),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "ai-eval" in result.output

    def test_unknown_backend_exits_code_2(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("alpha")]):
            result = CliRunner().invoke(app, ["eval", "--backend", "magic", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 2
        assert "unknown eval backend" in result.output


class TestEvalPinnedRegressions:
    def test_passing_corpus_renders_pass_and_exits_zero(self) -> None:
        check = RegressionCheck(
            failure_class="synthetic",
            invariant="ok",
            predicate=lambda: True,
        )
        good = RegressionReport(results=(CheckResult(check=check, ok=True, skipped=False, detail=""),))
        with patch("teatree.cli.eval.lanes.run_regression_corpus", return_value=good):
            result = CliRunner().invoke(app, ["eval", "pinned-regressions"])
        assert result.exit_code == 0, result.output
        assert "0 failed" in result.output
        assert "PASS synthetic" in result.output

    def test_reports_failure_and_exits_nonzero(self) -> None:
        check = RegressionCheck(
            failure_class="synthetic",
            invariant="never",
            predicate=lambda: False,
        )
        result_row = CheckResult(check=check, ok=False, skipped=False, detail="invariant violated")
        bad = RegressionReport(results=(result_row,))
        with patch("teatree.cli.eval.lanes.run_regression_corpus", return_value=bad):
            result = CliRunner().invoke(app, ["eval", "pinned-regressions"])
        assert result.exit_code == 1
        assert "FAIL synthetic" in result.output

    def test_json_format_emits_checks(self) -> None:
        check = RegressionCheck(
            failure_class="synthetic",
            invariant="ok",
            predicate=lambda: True,
        )
        good = RegressionReport(results=(CheckResult(check=check, ok=True, skipped=False, detail=""),))
        with patch("teatree.cli.eval.lanes.run_regression_corpus", return_value=good):
            result = CliRunner().invoke(app, ["eval", "pinned-regressions", "--format", "json"])
        assert result.exit_code == 0
        output = result.output
        payload = json.loads(output[output.index("{") : output.rindex("}") + 1])
        assert payload["ok"] is True
        assert payload["checks"][0]["failure_class"] == "synthetic"

    def test_old_regression_command_is_gone(self) -> None:
        result = CliRunner().invoke(app, ["eval", "regression"])
        assert result.exit_code != 0, result.output


class TestEvalNegativeControl:
    def test_exits_zero_when_harness_catches_the_planted_violation(self) -> None:
        result = CliRunner().invoke(app, ["eval", "negative-control"])
        assert result.exit_code == 0
        assert "worktree_first" in result.output
        assert "Edit" in result.output

    def test_exits_nonzero_when_harness_fails_to_catch(self) -> None:
        outcome = NegativeControlOutcome(
            scenario_name="worktree_first",
            result=ScenarioResult(
                spec=_spec("worktree_first"),
                run=_run("worktree_first"),
                matcher_results=(),
                skipped=False,
            ),
            offending_tool_call=None,
        )
        with patch("teatree.cli.eval.negative_control.run_negative_control", return_value=outcome):
            result = CliRunner().invoke(app, ["eval", "negative-control"])
        assert result.exit_code == 1

    def test_json_format_reports_caught_and_offending_call(self) -> None:
        result = CliRunner().invoke(app, ["eval", "negative-control", "--format", "json"])
        assert result.exit_code == 0
        output = result.output
        payload = json.loads(output[output.index("{") : output.rindex("}") + 1])
        assert payload["caught"] is True
        assert payload["scenario"] == "worktree_first"
        assert payload["offending_tool_call"]["name"] == "Edit"

    def test_unknown_format_exits_with_code_2(self) -> None:
        result = CliRunner().invoke(app, ["eval", "negative-control", "--format", "yaml"])
        assert result.exit_code == 2
        assert "unknown --format" in result.output


class TestEvalCoverage:
    def test_clean_corpus_exits_zero_and_renders_table(self) -> None:
        report = _coverage()
        with patch("teatree.cli.eval.lanes.skill_eval_coverage", return_value=report):
            result = CliRunner().invoke(app, ["eval", "coverage"])
        assert result.exit_code == 0, result.output
        assert "ship" in result.output
        assert "0 gap(s)" in result.output

    def test_a_gap_exits_nonzero_and_still_reports_it(self) -> None:
        with patch("teatree.cli.eval.lanes.skill_eval_coverage", return_value=_coverage(gaps=("loops",))):
            result = CliRunner().invoke(app, ["eval", "coverage"])
        assert result.exit_code == 1, result.output
        assert "loops" in result.output
        assert "1 gap(s)" in result.output

    def test_the_retired_opt_in_flag_is_gone(self) -> None:
        # The verdict is the default now, so the flag that used to buy it must not
        # linger as a no-op that reads like the enforcement is still opt-in.
        with patch("teatree.cli.eval.lanes.skill_eval_coverage", return_value=_coverage()):
            result = CliRunner().invoke(app, ["eval", "coverage", "--fail-on-gap"])
        assert result.exit_code == 2, result.output

    def test_json_format_lists_gaps(self) -> None:
        with patch("teatree.cli.eval.lanes.skill_eval_coverage", return_value=_coverage(gaps=("loops",))):
            result = CliRunner().invoke(app, ["eval", "coverage", "--format", "json"])
        assert result.exit_code == 1, result.output
        payload = json.loads(result.output[result.output.index("{") : result.output.rindex("}") + 1])
        assert payload["gaps"] == ["loops"]

    def test_unknown_format_exits_with_code_2(self) -> None:
        with patch("teatree.cli.eval.lanes.skill_eval_coverage", return_value=_coverage()):
            result = CliRunner().invoke(app, ["eval", "coverage", "--format", "yaml"])
        assert result.exit_code == 2
        assert "unknown --format" in result.output


class TestEvalAllCorpusGradeLane:
    """The deterministic corpus part runs as a model-free lane in the full suite."""

    def test_corpus_grade_lane_runs_in_the_model_free_suite(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "corpus-grade" in result.output
        assert "judge-skipped" in result.output

    def test_failing_corpus_grade_fails_the_suite(self, tmp_path: Path) -> None:
        failing = [CorpusGradeRow(entry_id="x_entry", oracle="matcher", verdict="fail", detail="1/1 matchers failed")]
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.grade_shipped_corpus", return_value=failing),
        ):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output
        assert "corpus-grade" in result.output

    def test_all_judge_corpus_is_not_a_green_pass_and_strict_catches_it(self, tmp_path: Path) -> None:
        # A corpus that graded nothing deterministically (all judge-skipped) must
        # not read as a green PASS: default stays exit 0 but flags needs-setup,
        # and --strict fails on it (the vacuous-green guard).
        all_skip = [CorpusGradeRow(entry_id="j_entry", oracle="judge", verdict="skip", detail="judge")]
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.grade_shipped_corpus", return_value=all_skip),
        ):
            default_run = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert default_run.exit_code == 0, default_run.output
        assert "needs setup" in default_run.output.lower(), default_run.output

        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.grade_shipped_corpus", return_value=all_skip),
        ):
            strict_run = CliRunner().invoke(
                app, ["eval", "--model-free", "--strict", "--transcript-dir", str(tmp_path)]
            )
        assert strict_run.exit_code == 1, strict_run.output


class TestEvalAllSkillCommandValidityLane:
    """Tier-1 runs as a model-free lane and FAILs on a stale `t3 …` reference."""

    def test_command_validity_lane_runs_in_the_model_free_suite(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")]):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "skill-command-validity" in result.output

    def test_stale_command_reference_fails_the_suite(self, tmp_path: Path) -> None:
        with _patch_all_lanes([_spec("worktree_first")], command_validity_ok=False):
            result = CliRunner().invoke(app, ["eval", "--model-free", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output
        assert "skill-command-validity" in result.output


class TestEvalAllSkillProseJudgeLaneAdvisory:
    """Tier-3 runs on the metered path but is ADVISORY — never fails the suite."""

    def test_prose_judge_lane_runs_on_the_metered_backend(self, tmp_path: Path) -> None:
        # The prose-judge fires the LIVE metered ClaudeJudge, so it runs only under
        # the explicit metered opt-in (`--backend api`), never the default lane.
        # The metered AI lane is stubbed to a pass so the assertion isolates the
        # prose-judge lane's presence, not the AI runner's verdict.
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=_ai_outcome()),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        assert "skill-prose-judge" in result.output
        assert "advisory" in result.output.lower()

    def test_bare_eval_does_not_invoke_the_live_judge(self, tmp_path: Path) -> None:
        # Bare `t3 eval` (default subscription backend, advertised "no API spend")
        # must NOT fire the live metered prose-judge — gate it on the metered
        # opt-in, not merely on `not --model-free`.
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_prose_judge") as prose,
        ):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        prose.assert_not_called()
        assert "skill-prose-judge" not in result.output, result.output

    def test_model_free_drops_the_prose_judge_even_with_sdk_backend(self, tmp_path: Path) -> None:
        # `--model-free` runs only the host-safe deterministic lanes — it is never
        # metered, so the prose-judge is dropped even when `--backend api` is given.
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_prose_judge") as prose,
        ):
            result = CliRunner().invoke(
                app, ["eval", "--model-free", "--backend", "api", "--transcript-dir", str(tmp_path)]
            )
        assert result.exit_code == 0, result.output
        prose.assert_not_called()
        assert "skill-prose-judge" not in result.output, result.output

    def test_low_prose_score_does_not_fail_the_suite(self, tmp_path: Path) -> None:
        # a weakest skill scored 0.2 is rendered + nominated but never fails the run
        weak = ProseJudgeReport(scores=(ProseScore("worst", 0.0, "advisory"),), skipped=0)
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_prose_judge", return_value=weak),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=_ai_outcome()),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output


_API_MODEL = "claude-opus-4-8"


def _api_spec(tmp_path: Path) -> EvalSpec:
    agent = tmp_path / "agent.md"
    agent.write_text("# fake skill\n\nbody\n", encoding="utf-8")
    return EvalSpec(
        name="alpha",
        scenario="s",
        agent_path=str(agent),
        prompt="do",
        matchers=(),
        source_path=tmp_path / "spec.yaml",
        model=_API_MODEL,
    )


def _api_result_message() -> ResultMessage:
    """What the api transport yields when it billed nothing but the turn used tokens."""
    model_usage: dict[str, dict[str, object]] = {_API_MODEL: {}}
    return ResultMessage(
        subtype="success",
        duration_ms=0,
        duration_api_ms=0,
        is_error=False,
        num_turns=1,
        session_id="s1",
        total_cost_usd=None,
        usage={
            "input_tokens": 12_000,
            "output_tokens": 3_000,
            "cache_read_input_tokens": 40_000,
            "cache_creation_input_tokens": 8_000,
        },
        model_usage=model_usage,
        result="ok",
    )


class TestEvalAllSdkMeteredGuard:
    """The suite mirror of ``RunGuards.api_metered`` (#) — an api AI lane that meters $0 fails loud.

    A metered (``--backend api``) AI lane that graded scenarios but billed $0 is
    the vacuous-green ``$0.00 (no metered calls)`` state (the ``--bare`` OAuth
    bug). ``t3 eval run`` already turns this RED at its boundary; bare ``t3 eval``
    must too, otherwise a green AI-lane row reads as validated when nothing ran.
    """

    def test_executed_but_unmetered_sdk_suite_fails_loud(self, tmp_path: Path) -> None:
        # Graded (not skipped), matchers pass, but $0 metered → vacuous-green.
        graded_zero = evaluate(_spec("alpha"), _run("alpha", tool_calls=_PASSING_CALL, cost_usd=0.0))
        outcome = _ai_outcome(results=(graded_zero,))
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_prose_judge", return_value=_prose_report()),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=outcome),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 1, result.output
        assert "metered" in result.output.lower(), result.output

    def test_metered_sdk_suite_passes(self, tmp_path: Path) -> None:
        # The same graded run WITH real metered cost stays green — proves the
        # guard keys on cost, not on the AI-lane verdict (anti-vacuous companion).
        graded_cost = evaluate(_spec("alpha"), _run("alpha", tool_calls=_PASSING_CALL, cost_usd=0.0556))
        outcome = _ai_outcome(results=(graded_cost,))
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_prose_judge", return_value=_prose_report()),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=outcome),
        ):
            result = CliRunner().invoke(app, ["eval", "--backend", "api", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output

    def test_api_suite_whose_only_figure_is_usage_derived_fails_loud(self, tmp_path: Path, capsys) -> None:
        """The guard sums cost_usd, so a derived figure hid a transport that billed nothing.

        Driven through the real runner rather than a hand-built $0 run: the whole defect
        was that this shape did NOT arrive as $0. An api transport that reported no cost
        had its token usage priced at list, the guard summed a spending lane, and the
        suite went green on a run nothing metered.
        """
        spec = _api_spec(tmp_path)

        async def _query(*, prompt: str, options=None, **_):
            await asyncio.sleep(0)
            yield AssistantMessage(content=[TextBlock(text="answer")], model=_API_MODEL)
            yield _api_result_message()

        with (
            patch("teatree.eval.api_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("teatree.eval.api_runner.query", _query),
        ):
            run = ApiInProcessRunner(ApiRunnerParams(workspace=tmp_path)).run(spec)

        with pytest.raises(SystemExit) as exc:
            _assert_ai_lane_not_vacuous(backend="api", results=[evaluate(spec, run)])

        assert exc.value.code == 1
        assert "metered" in capsys.readouterr().err.lower()

    def test_transcript_suite_with_zero_cost_stays_green(self, tmp_path: Path) -> None:
        # The default transcript backend runs no model by design — a $0 graded
        # run must NOT trip the api-only guard.
        graded_zero = evaluate(_spec("alpha"), _run("alpha", tool_calls=_PASSING_CALL, cost_usd=0.0))
        lane = LaneResult(name="ai-eval", cost="transcript ($0)", passed=True, skipped=False, detail="1 graded")
        outcome = AiLaneOutcome(lane=lane, results=[graded_zero])
        with (
            _patch_all_lanes([_spec("worktree_first")]),
            patch("teatree.cli.eval.all.run_ai_lane", return_value=outcome),
        ):
            result = CliRunner().invoke(app, ["eval", "--transcript-dir", str(tmp_path)])
        assert result.exit_code == 0, result.output


class TestSuiteMeteredImpliesStrict:
    """A metered (``--backend api``) suite IMPLIES strict — a needs-setup lane fails loud (§4c).

    Without a metered backend only ``--strict`` escalates a setup-skip; under an
    explicit metered backend a skipped-for-setup lane is a fail-loud, not a
    silent green (a metered run that could not set a lane up never validated it).
    """

    def _lanes(self) -> list[LaneResult]:
        return [
            LaneResult(name="pinned-regressions", cost="model-free", passed=True, skipped=False, detail="ok"),
            LaneResult(
                name="ai-eval",
                cost="metered",
                passed=True,
                skipped=True,
                detail="no transcripts",
                setup_hint="produce transcripts in-session",
            ),
        ]

    def test_metered_setup_skip_fails_without_strict(self) -> None:
        assert _suite_should_fail(self._lanes(), strict=False, metered=True) is True

    def test_unmetered_setup_skip_stays_green_without_strict(self) -> None:
        assert _suite_should_fail(self._lanes(), strict=False, metered=False) is False

    def test_unmetered_setup_skip_fails_under_explicit_strict(self) -> None:
        assert _suite_should_fail(self._lanes(), strict=True, metered=False) is True

    def test_all_green_never_fails(self) -> None:
        green = [LaneResult(name="x", cost="model-free", passed=True, skipped=False, detail="ok")]
        assert _suite_should_fail(green, strict=True, metered=True) is False


class TestRunGuardsJudgeMetered:
    """``RunGuards.judge_metered`` turns a judge-oracle run that judged nothing RED (§4a)."""

    def _result(self, *, judge: object) -> ScenarioResult:
        return ScenarioResult(
            spec=_spec("alpha"),
            run=_run("alpha", tool_calls=_PASSING_CALL),
            matcher_results=(),
            skipped=False,
            judge=judge,
        )

    def test_judge_requested_all_skipped_raises_exit(self) -> None:
        skipped = self._result(judge=JudgeOutcome(passed=True, skipped=True, rationale="claude absent"))
        with pytest.raises(typer.Exit):
            RunGuards.judge_metered(judge_requested=True, results=[skipped])

    def test_judge_actually_graded_does_not_raise(self) -> None:
        graded = self._result(judge=JudgeOutcome(passed=True, skipped=False, rationale="graded"))
        RunGuards.judge_metered(judge_requested=True, results=[graded])

    def test_no_judge_oracle_does_not_raise(self) -> None:
        RunGuards.judge_metered(judge_requested=True, results=[self._result(judge=None)])
