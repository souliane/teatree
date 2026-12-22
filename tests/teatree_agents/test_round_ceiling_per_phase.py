"""The wall-clock work ceiling is eight hours for every phase but coordinating; a task that never pushed keeps its first push."""

import asyncio
from typing import TYPE_CHECKING, Any, cast

import pytest
from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage

from teatree.agents.round_ceiling import PUSHED_ROUND_CEILING, WORK_CEILING_SECONDS, RoundCeiling, work_ceiling_minutes

if TYPE_CHECKING:
    from claude_agent_sdk.types import HookContext, PreToolUseHookInput

_MINUTE = 60.0
_PHASES = ("planning", "coding", "debugging", "testing", "reviewing", "retrospecting", "docs_refresh", "shipping", "")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def work(self, minutes: float) -> None:
        self.now += minutes * _MINUTE


def _ceiling(phase: str, clock: _Clock) -> RoundCeiling:
    return RoundCeiling(enforce_by_observation=False, phase=phase, clock=clock)


def _verdict(ceiling: RoundCeiling, command: str) -> dict[str, Any]:
    payload = cast("PreToolUseHookInput", {"tool_name": "Bash", "tool_input": {"command": command}})
    return cast("dict[str, Any]", asyncio.run(ceiling.pre_tool_use(payload, None, cast("HookContext", {}))))


def _refusal(ceiling: RoundCeiling, command: str = "git push origin HEAD") -> str:
    verdict = _verdict(ceiling, command)
    if verdict.get("hookSpecificOutput", {}).get("permissionDecision") != "deny":
        return ""
    return str(verdict["hookSpecificOutput"]["permissionDecisionReason"])


def _pushed(ceiling: RoundCeiling, rounds: int) -> None:
    for n in range(rounds):
        use = ToolUseBlock(id=f"push-{n}", name="Bash", input={"command": "git push origin HEAD"})
        ceiling.observe(AssistantMessage(content=[use], model="m"))
        ceiling.observe(UserMessage(content=[ToolResultBlock(tool_use_id=f"push-{n}", content="", is_error=False)]))


class TestEveryPhaseButCoordinatingGetsEightHours:
    def test_the_ceiling_of_each_phase(self) -> None:
        assert WORK_CEILING_SECONDS == 480 * _MINUTE
        assert {phase: work_ceiling_minutes(phase) for phase in _PHASES} == dict.fromkeys(_PHASES, 480)
        assert work_ceiling_minutes("coordinating") is None

    def test_a_coding_task_that_pushed_once_is_refused_after_481_minutes_and_allowed_at_479(self) -> None:
        clock = _Clock()
        ceiling = _ceiling("coding", clock)
        _pushed(ceiling, 1)
        clock.work(479)
        assert _refusal(ceiling) == ""

        clock.work(2)
        reason = _refusal(ceiling)

        assert "coding" in reason
        assert "480" in reason
        assert ceiling.handoff.startswith("this task has worked 481 minutes (the coding ceiling is 480 minutes)")

    def test_a_shipping_task_is_cut_at_the_same_eight_hours(self) -> None:
        clock = _Clock()
        ceiling = _ceiling("shipping", clock)
        clock.work(479)
        assert _refusal(ceiling) == ""

        clock.work(2)

        assert "shipping" in _refusal(ceiling)

    def test_a_coding_task_that_never_pushed_keeps_its_first_push_past_the_ceiling(self) -> None:
        clock = _Clock()
        ceiling = _ceiling("coding", clock)
        clock.work(600)

        assert _refusal(ceiling) == ""
        assert _refusal(ceiling, "t3 teatree tool verify-gates --all") == ""


class TestACoordinatingTaskIsNeverCutForAge:
    @pytest.mark.parametrize("hours", [9, 24, 72])
    def test_a_coordinating_task_that_pushed_is_never_refused_for_its_age(self, hours: int) -> None:
        clock = _Clock()
        ceiling = _ceiling("coordinating", clock)
        _pushed(ceiling, 1)
        clock.work(hours * 60)

        assert _refusal(ceiling) == ""


class TestThePushedRoundsCeilingStays:
    def test_a_coding_task_is_refused_its_fourth_pushed_round_within_the_time_limit(self) -> None:
        ceiling = _ceiling("coding", _Clock())
        _pushed(ceiling, PUSHED_ROUND_CEILING)

        assert f"{PUSHED_ROUND_CEILING} rounds" in _refusal(ceiling)
