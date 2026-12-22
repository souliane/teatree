"""``t3 eval parity`` grades the same scenarios on both agent lanes and names where they disagree."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from typer.testing import CliRunner

from teatree.cli import app
from teatree.eval.backends import API_BACKEND, PYDANTIC_AI_BACKEND
from teatree.eval.harness_failure import HOOKS_NOT_REGISTERED_REASON
from teatree.eval.models import EvalRun, EvalSpec, EvalToolCall, Matcher


def _spec(name: str) -> EvalSpec:
    return EvalSpec(
        name=name,
        scenario="sc",
        agent_path="skills/code/SKILL.md",
        prompt="p",
        matchers=(Matcher(kind="positive", tool="Bash", arg_path="command", operator="contains", value="pytest"),),
        source_path=Path("x.yaml"),
    )


class _LaneRunner:
    """One lane's model boundary: it runs the expected command for the scenarios it gets right."""

    def __init__(self, right: set[str], unmeasured: dict[str, EvalRun | Exception] | None = None) -> None:
        self._right = right
        self._unmeasured = unmeasured or {}
        self.ran: list[str] = []

    def run(self, spec: EvalSpec) -> EvalRun:
        self.ran.append(spec.name)
        if isinstance(outcome := self._unmeasured.get(spec.name), Exception):
            raise outcome
        if outcome is not None:
            return outcome
        command = "pytest -q" if spec.name in self._right else "echo skipped the tests"
        return EvalRun(
            spec_name=spec.name,
            tool_calls=(EvalToolCall(name="Bash", input={"command": command}, turn=1),),
            text_blocks=("done",),
            terminal_reason="success",
            is_error=False,
            raw_stdout="",
            raw_stderr="",
        )


def _invoke(*names: str, api: _LaneRunner | set[str], pydantic_ai: _LaneRunner | set[str]) -> object:
    lanes = {
        lane: runner if isinstance(runner, _LaneRunner) else _LaneRunner(runner)
        for lane, runner in ((API_BACKEND, api), (PYDANTIC_AI_BACKEND, pydantic_ai))
    }
    with (
        patch("teatree.cli.eval.parity.should_route_to_docker", return_value=False),
        patch("teatree.cli.eval.parity.discover_specs", return_value=[_spec("alpha"), _spec("beta")]),
        patch("teatree.cli.eval.parity.make_runner", side_effect=lambda backend, *_a, **_k: lanes[backend]),
    ):
        return CliRunner().invoke(app, ["eval", "parity", *names])


class TestBothLanesGradeTheSameScenarios(TestCase):
    def test_lanes_that_agree_pass_the_parity_run(self) -> None:
        result = _invoke(api={"alpha"}, pydantic_ai={"alpha"})

        assert result.exit_code == 0, result.output
        assert "alpha" in result.output and "beta" in result.output
        assert "the lanes agree on 2 of 2 scenarios" in result.output

    def test_a_scenario_the_lanes_grade_differently_is_named_and_fails_the_run(self) -> None:
        result = _invoke(api={"alpha", "beta"}, pydantic_ai={"alpha"})

        assert result.exit_code == 1, result.output
        assert f"beta: {API_BACKEND} pass, {PYDANTIC_AI_BACKEND} fail" in result.output
        assert "the lanes agree on 1 of 2 scenarios" in result.output


class TestTheNamedScenariosAreTheOnesGraded(TestCase):
    def test_only_the_named_scenario_runs_on_either_lane(self) -> None:
        api, pydantic_ai = _LaneRunner({"beta"}), _LaneRunner({"beta"})

        result = _invoke("beta", api=api, pydantic_ai=pydantic_ai)

        assert result.exit_code == 0, result.output
        assert api.ran == pydantic_ai.ran == ["beta"]
        assert "the lanes agree on 1 of 1 scenarios" in result.output

    def test_an_unknown_name_is_refused_before_any_lane_runs(self) -> None:
        api, pydantic_ai = _LaneRunner(set()), _LaneRunner(set())

        result = _invoke("beta", "gamma", api=api, pydantic_ai=pydantic_ai)

        assert result.exit_code == 2, result.output
        assert "unknown scenario(s): gamma" in result.output
        assert api.ran == pydantic_ai.ran == []

    def test_the_ci_container_grades_the_same_named_scenarios(self) -> None:
        with (
            patch("teatree.cli.eval.parity.should_route_to_docker", return_value=True),
            patch("teatree.cli.eval.parity.run_eval_in_docker", return_value=1) as container,
        ):
            result = CliRunner().invoke(app, ["eval", "parity", "beta"])

        assert result.exit_code == 1, result.output
        container.assert_called_once_with(["parity", "beta"])


@pytest.mark.parametrize(
    ("unmeasured", "verdict"),
    [
        (RuntimeError("provider refused the request"), "error"),
        (EvalRun.skipped("alpha", "claude binary not on PATH"), "skip"),
        (EvalRun.terminal("alpha", terminal_reason=HOOKS_NOT_REGISTERED_REASON), "harness failed"),
    ],
)
def test_a_scenario_neither_lane_measured_is_no_agreement(unmeasured: EvalRun | Exception, verdict: str) -> None:
    result = _invoke(
        api=_LaneRunner({"beta"}, {"alpha": unmeasured}),
        pydantic_ai=_LaneRunner({"beta"}, {"alpha": unmeasured}),
    )

    assert result.exit_code == 1, result.output
    assert f"alpha: {API_BACKEND} {verdict}, {PYDANTIC_AI_BACKEND} {verdict}" in result.output
    assert "beta: pass on both lanes" in result.output
    assert "the lanes agree on 1 of 2 scenarios" in result.output
