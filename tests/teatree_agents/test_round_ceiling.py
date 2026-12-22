"""A phase task stops at its next round boundary once it has worked eight hours or pushed three rounds.

Without it a shipping task can repeat fix / verify-gates / push rounds against a moving main,
holding its claim and a deploy drain. The ceiling holds on
every runtime: a hook runtime has the round start refused before it runs, and a runtime
without hooks is stopped by the driver as the round starts.
"""

import asyncio
from typing import TYPE_CHECKING, Any, cast

import pytest
from claude_agent_sdk import AssistantMessage, SystemMessage, ToolResultBlock, ToolUseBlock, UserMessage

from teatree.agents.round_ceiling import (
    PUSHED_ROUND_CEILING,
    ROUND_STARTED,
    WORK_CEILING_SECONDS,
    RoundCeiling,
    is_a_push,
    starts_a_round,
)

if TYPE_CHECKING:
    from claude_agent_sdk.types import HookContext, PreToolUseHookInput


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _hook(ceiling: RoundCeiling, command: str, tool: str = "Bash") -> dict[str, Any]:
    payload = cast("PreToolUseHookInput", {"tool_name": tool, "tool_input": {"command": command}})
    return cast("dict[str, Any]", asyncio.run(ceiling.pre_tool_use(payload, None, cast("HookContext", {}))))


def _refused(verdict: dict[str, Any]) -> bool:
    return verdict.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def _ran(ceiling: RoundCeiling, command: str, *, tool_id: str, failed: bool = False) -> None:
    ceiling.observe(
        AssistantMessage(content=[ToolUseBlock(id=tool_id, name="Bash", input={"command": command})], model="m")
    )
    ceiling.observe(UserMessage(content=[ToolResultBlock(tool_use_id=tool_id, content="", is_error=failed)]))


def _push_rounds(ceiling: RoundCeiling, rounds: int) -> None:
    for n in range(rounds):
        _ran(ceiling, "git push origin HEAD", tool_id=f"push-{n}")


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git push origin HEAD",
        "git -C /work/tree push origin feature",
        "git -c push.default=current push",
        "git --git-dir=/w/.git --work-tree /w push",
        "cd /work/tree && git push 2>&1 | tail -5",
        "timeout 600 git push",
        "env GIT_TRACE=1 git push",
        "FOO=1 git -C /w push",
        "bash -c 'git -C /w push origin b'",
        "/bin/zsh -lc 'git -C /w push origin b'",
        'bash -lc "t3 demo push --repo /w"',
        "sh -xc 'git push'",
        "bash -e -c 'git push'",
        "bash -lic 'git push'",
        "bash -o pipefail -c 'git push 2>&1 | tail -3'",
        "t3 push",
        "t3 push --repo /w",
        "git push --force-with-lease origin HEAD",
        "t3 teatree tool verify-gates --all",
        "uv run t3 tool verify-gates",
    ],
)
def test_every_spelling_of_a_round_start_is_recognised(command: str) -> None:
    assert starts_a_round(command)


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "echo t3 push notes",
        "git log --grep push",
        "git commit -m 'push later'",
        "git -C push status",
        "grep -rn verify-gates docs",
        "cat 'unterminated",
        "bash -l ./push.sh",
        "/bin/zsh -lc 'git status'",
    ],
)
def test_commands_that_only_mention_a_push_are_not_round_starts(command: str) -> None:
    assert not starts_a_round(command)


@pytest.mark.parametrize(
    "command",
    [
        "bash <<'EOF'\ngit push\nEOF",
        "x=$(git log -1);&>log git push",
        "git commit -F - <<'EOF'\nit's\nEOF\ngit push",
    ],
)
def test_a_push_a_shell_reads_starts_a_round(command: str) -> None:
    assert starts_a_round(command)


@pytest.mark.parametrize(
    "command",
    [
        "git push origin feat 2>&1 | tee >(grep x)",
        "(git push origin feat)>log",
        "git push origin feat > >(tee log)",
        "git push origin feat; diff <(git log) x",
    ],
)
def test_a_push_beside_a_process_substitution_or_a_redirect_is_counted(command: str) -> None:
    assert is_a_push(command)


def test_a_here_document_body_that_is_data_starts_no_round() -> None:
    assert not starts_a_round("git commit -F - <<'EOF'\ngit push origin main\nEOF")


@pytest.mark.parametrize(
    "command",
    [
        "t3 push --help",
        "t3 push -h",
        "git push --help",
        "git push -h",
        "git push --dry-run",
        "git -C /w push --dry-run origin feature",
        "t3 tool verify-gates --help",
        "bash -lc 'git push --dry-run'",
        "cd /w && t3 push --repo /w --help",
    ],
)
def test_reading_the_help_of_a_push_or_trying_it_dry_starts_no_round(command: str) -> None:
    assert not starts_a_round(command)


class TestTheHookRefusesTheRoundStart:
    def test_rounds_inside_both_ceilings_proceed(self) -> None:
        ceiling = RoundCeiling(enforce_by_observation=False, clock=_Clock())

        assert not _refused(_hook(ceiling, "t3 tool verify-gates"))
        assert not _refused(_hook(ceiling, "git push origin HEAD"))

    def test_the_push_after_the_last_allowed_round_is_refused_with_the_handoff(self) -> None:
        ceiling = RoundCeiling(enforce_by_observation=False, clock=_Clock())
        _push_rounds(ceiling, PUSHED_ROUND_CEILING)

        verdict = _hook(ceiling, "git -C /w push")

        assert _refused(verdict)
        reason = verdict["hookSpecificOutput"]["permissionDecisionReason"]
        assert "bounded continuation" in reason
        assert f"{PUSHED_ROUND_CEILING} rounds" in reason

    def test_the_refusal_asks_for_no_user_input_and_names_the_factory_continuation(self) -> None:
        ceiling = RoundCeiling(enforce_by_observation=False, clock=_Clock())
        _push_rounds(ceiling, PUSHED_ROUND_CEILING)

        reason = _hook(ceiling, "git push")["hookSpecificOutput"]["permissionDecisionReason"]

        assert "needs_user_input" not in reason
        assert "the factory is stopping this run" in reason.lower()
        assert "check the branch and pipeline" in reason

    def test_a_refused_or_failed_push_is_not_a_round(self) -> None:
        ceiling = RoundCeiling(enforce_by_observation=False, clock=_Clock())
        _push_rounds(ceiling, PUSHED_ROUND_CEILING - 1)
        _ran(ceiling, "git push", tool_id="denied", failed=True)

        assert not _refused(_hook(ceiling, "git push"))

    def test_a_new_round_after_eight_hours_is_refused(self) -> None:
        clock = _Clock()
        ceiling = RoundCeiling(enforce_by_observation=False, clock=clock)
        clock.now += WORK_CEILING_SECONDS + 1

        assert _refused(_hook(ceiling, "t3 teatree tool verify-gates --all"))
        assert _refused(_hook(ceiling, "git -c k=v push"))

    def test_work_inside_a_round_is_never_cut_off(self) -> None:
        clock = _Clock()
        ceiling = RoundCeiling(enforce_by_observation=False, clock=clock)
        clock.now += WORK_CEILING_SECONDS + 1

        assert not _refused(_hook(ceiling, "uv run pytest tests/test_x.py"))
        assert not _refused(_hook(ceiling, "git push", tool="Read"))

    def test_a_hook_runtime_is_never_stopped_by_observation(self) -> None:
        ceiling = RoundCeiling(enforce_by_observation=False, clock=_Clock())
        _push_rounds(ceiling, PUSHED_ROUND_CEILING + 1)

        assert ceiling.handoff == ""


class TestReadingTheHelpOfAPushIsNoPushedRound:
    def test_help_reads_count_as_no_pushed_round_and_are_not_refused_past_the_work_ceiling(self) -> None:
        clock = _Clock()
        ceiling = RoundCeiling(enforce_by_observation=False, clock=clock)
        for n in range(PUSHED_ROUND_CEILING):
            _ran(ceiling, "t3 push --help", tool_id=f"help-{n}")

        assert not _refused(_hook(ceiling, "git push origin HEAD"))

        clock.now += WORK_CEILING_SECONDS + 1

        assert not _refused(_hook(ceiling, "t3 push --help"))
        assert _refused(_hook(ceiling, "git push origin HEAD"))


class TestIdleTimeIsLeftOutOfTheWorkClock:
    def test_a_long_wait_the_session_spent_idle_is_not_worked_time(self) -> None:
        clock = _Clock()
        resting = RoundCeiling(enforce_by_observation=False, clock=clock)
        busy = RoundCeiling(enforce_by_observation=False, clock=clock)
        resting.idle_observed(idle=True)
        clock.now += WORK_CEILING_SECONDS + 3600
        resting.idle_observed(idle=False)

        assert not _refused(_hook(resting, "git push origin HEAD"))
        assert _refused(_hook(busy, "git push origin HEAD"))

    def test_a_session_still_idle_when_the_round_starts_has_worked_only_before_the_wait(self) -> None:
        clock = _Clock()
        ceiling = RoundCeiling(enforce_by_observation=False, clock=clock)
        ceiling.idle_observed(idle=True)
        clock.now += WORK_CEILING_SECONDS + 3600

        assert not _refused(_hook(ceiling, "git push origin HEAD"))

    def test_the_work_done_before_and_after_the_wait_still_adds_up(self) -> None:
        clock = _Clock()
        ceiling = RoundCeiling(enforce_by_observation=False, clock=clock)
        clock.now += WORK_CEILING_SECONDS - 10 * 60
        ceiling.idle_observed(idle=True)
        clock.now += 5 * 3600
        ceiling.idle_observed(idle=False)
        clock.now += 5 * 60

        assert not _refused(_hook(ceiling, "git push origin HEAD"))

        clock.now += 10 * 60

        assert _refused(_hook(ceiling, "git push origin HEAD"))


class TestTheResidentCoordinatorIsNeverStoppedAtARoundBoundary:
    def test_neither_its_age_nor_its_pushed_rounds_refuse_a_round_that_any_other_task_is_refused(self) -> None:
        clock = _Clock()
        resident = RoundCeiling(
            enforce_by_observation=False, phase="coordinating", resident_coordinator=True, clock=clock
        )
        other = RoundCeiling(enforce_by_observation=False, phase="coordinating", clock=clock)
        for ceiling in (resident, other):
            _push_rounds(ceiling, PUSHED_ROUND_CEILING)
        clock.now += WORK_CEILING_SECONDS + 1

        assert not _refused(_hook(resident, "git push origin HEAD"))
        assert not _refused(_hook(resident, "t3 tool verify-gates"))
        assert resident.refused == 0
        assert resident.handoff == ""
        assert _refused(_hook(other, "git push origin HEAD"))

    def test_a_runtime_without_hooks_never_asks_for_its_hand_off(self) -> None:
        clock = _Clock()
        resident = RoundCeiling(
            enforce_by_observation=True, phase="coordinating", resident_coordinator=True, clock=clock
        )
        _push_rounds(resident, PUSHED_ROUND_CEILING)
        clock.now += WORK_CEILING_SECONDS + 1

        resident.observe(SystemMessage(subtype=ROUND_STARTED, data={"command": "git push origin HEAD"}))

        assert resident.handoff == ""


class TestARuntimeWithoutHooksIsStoppedAsTheRoundStarts:
    def test_a_round_starting_past_the_push_ceiling_asks_for_the_handoff(self) -> None:
        ceiling = RoundCeiling(enforce_by_observation=True, clock=_Clock())
        _push_rounds(ceiling, PUSHED_ROUND_CEILING)
        assert ceiling.handoff == ""

        ceiling.observe(SystemMessage(subtype=ROUND_STARTED, data={"command": "git -C /w push"}))

        assert f"{PUSHED_ROUND_CEILING} rounds" in ceiling.handoff

    def test_a_round_starting_past_eight_hours_asks_for_the_handoff(self) -> None:
        clock = _Clock()
        ceiling = RoundCeiling(enforce_by_observation=True, clock=clock)
        clock.now += WORK_CEILING_SECONDS + 1

        ceiling.observe(
            AssistantMessage(
                content=[ToolUseBlock(id="v", name="Bash", input={"command": "t3 tool verify-gates"})], model="m"
            )
        )

        assert "minutes" in ceiling.handoff

    def test_other_commands_never_ask_for_it(self) -> None:
        clock = _Clock()
        ceiling = RoundCeiling(enforce_by_observation=True, clock=clock)
        clock.now += WORK_CEILING_SECONDS + 1

        ceiling.observe(SystemMessage(subtype=ROUND_STARTED, data={"command": "uv run pytest"}))

        assert ceiling.handoff == ""


def test_eight_hours_is_the_work_ceiling_and_three_rounds_the_other() -> None:
    assert WORK_CEILING_SECONDS == 8 * 60 * 60
    assert PUSHED_ROUND_CEILING == 3
