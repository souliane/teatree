# test-path: cross-cutting
"""Wall-clock responsiveness dimension of the orchestrator nudge (§2).

The count-based nudge steers the orchestrator to yield once a turn
crosses N tool calls. That misses the SLOW-but-few-calls failure: a handful
of long-blocking calls can tie the session up for minutes without ever
crossing the tool-call budget. §2 adds a WALL-CLOCK dimension alongside
the count one: once the elapsed wall-clock since the last user-visible action
(the turn start) exceeds a fixed threshold, the same yield nudge fires
— independent of how many tool calls have been made.

Both dimensions are advisory (never a deny), fail-open, and
reset at every turn end, or at the first tool call after a new owner prompt.
"""

import json
from pathlib import Path

import pytest

from hooks.scripts import main_thread_budget, state_files, turn_clock
from hooks.scripts.main_thread_budget import handle_orchestrator_turn_budget_nudge, handle_reset_turn_tool_budget
from teatree.agent_sandbox.env_scope import scoped_env
from teatree.utils.agent_spawn_marker import dispatched_agent_env


@pytest.fixture(autouse=True)
def _state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_files, "STATE_DIR", tmp_path / "state")
    state_files.STATE_DIR.mkdir(parents=True, exist_ok=True)


def _budgets(monkeypatch: pytest.MonkeyPatch, *, count: int = 25, wall_clock: int = 180) -> None:
    monkeypatch.setattr(main_thread_budget, "ORCHESTRATOR_TURN_BUDGET", count)
    monkeypatch.setattr(main_thread_budget, "ORCHESTRATOR_TURN_WALL_CLOCK_SECONDS", wall_clock)


def _bash(session_id: str, command: str = "git status") -> dict:
    return {"session_id": session_id, "tool_name": "Bash", "tool_input": {"command": command}}


def _model_visible_nudge(stdout: str) -> str:
    """The nudge as Claude Code reads it: ONE object, nested under ``hookSpecificOutput`` for PreToolUse."""
    payload = json.loads(stdout)
    assert set(payload) == {"hookSpecificOutput"}
    assert payload["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    return payload["hookSpecificOutput"]["additionalContext"]


def _set_turn_start(session_id: str, monotonic_value: float) -> None:
    """Force the turn-start timestamp file so elapsed wall-clock is deterministic."""
    (state_files.STATE_DIR / f"{session_id}.{main_thread_budget._TURN_START_SUFFIX}").write_text(
        str(monotonic_value), encoding="utf-8"
    )


def test_the_shipped_budgets_are_twenty_five_calls_and_three_minutes() -> None:
    assert main_thread_budget.ORCHESTRATOR_TURN_BUDGET == 25
    assert main_thread_budget.ORCHESTRATOR_TURN_WALL_CLOCK_SECONDS == 180


class TestWallClockDimensionFiresIndependentOfCount:
    """The wall-clock nudge fires on elapsed TIME, not tool-call count."""

    def test_nudge_fires_when_elapsed_exceeds_threshold_with_few_calls(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Threshold 60s; count budget high so the count dimension never fires.
        _budgets(monkeypatch, count=1000, wall_clock=60)
        sid = "sess-wall-fire"
        # Pin the clock: turn started long ago.
        monkeypatch.setattr(turn_clock.time, "monotonic", lambda: 1000.0)
        _set_turn_start(sid, 900.0)  # 100s elapsed > 60s threshold
        handle_orchestrator_turn_budget_nudge(_bash(sid))
        out = capsys.readouterr().out
        assert out.strip(), "wall-clock nudge must emit additionalContext when elapsed exceeds the threshold"
        assert "responsiveness" in _model_visible_nudge(out).lower()

    def test_a_run_the_factory_dispatched_is_never_told_to_yield(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _budgets(monkeypatch, count=1, wall_clock=60)
        for name, value in scoped_env(dispatched_agent_env()).items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(turn_clock.time, "monotonic", lambda: 1000.0)
        _set_turn_start("sess-dispatched", 100.0)

        handle_orchestrator_turn_budget_nudge(_bash("sess-dispatched", "uv run pytest tests"))

        assert capsys.readouterr().out == ""

    def test_no_nudge_when_elapsed_below_threshold(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _budgets(monkeypatch, count=1000, wall_clock=60)
        sid = "sess-wall-quiet"
        monkeypatch.setattr(turn_clock.time, "monotonic", lambda: 1000.0)
        _set_turn_start(sid, 980.0)  # 20s elapsed < 60s threshold
        handle_orchestrator_turn_budget_nudge(_bash(sid))
        assert capsys.readouterr().out.strip() == "", "no nudge before the wall-clock threshold is crossed"

    def test_wall_clock_nudge_emitted_once_per_turn(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _budgets(monkeypatch, count=1000, wall_clock=30)
        sid = "sess-wall-once"
        monkeypatch.setattr(turn_clock.time, "monotonic", lambda: 500.0)
        _set_turn_start(sid, 400.0)  # 100s elapsed
        nudged = []
        for _call in range(2):
            handle_orchestrator_turn_budget_nudge(_bash(sid))
            nudged.append(bool(capsys.readouterr().out.strip()))
        assert nudged == [True, False], "the first crossing nudges, and the nudge is idempotent within a turn"

    def test_subagent_call_never_nudged_by_wall_clock(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _budgets(monkeypatch, wall_clock=30)
        sid = "sess-wall-sub"
        monkeypatch.setattr(turn_clock.time, "monotonic", lambda: 500.0)
        _set_turn_start(sid, 0.0)
        data = _bash(sid)
        data["agent_id"] = "sub-1"
        handle_orchestrator_turn_budget_nudge(data)
        assert capsys.readouterr().out.strip() == "", "sub-agents are exempt from the responsiveness nudge"


class TestCountDimensionStillFiresIndependently:
    """The count-based dimension keeps working with the wall-clock dimension off."""

    def test_count_nudge_fires_with_wall_clock_disabled(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Wall-clock disabled (0); a short count budget still nudges on call count.
        _budgets(monkeypatch, count=2, wall_clock=10**9)
        sid = "sess-count-only"
        # Turn started "now" so no wall-clock elapse.
        monkeypatch.setattr(turn_clock.time, "monotonic", lambda: 1000.0)
        _set_turn_start(sid, 1000.0)
        handle_orchestrator_turn_budget_nudge(_bash(sid))  # count 1, below budget
        assert capsys.readouterr().out.strip() == ""
        handle_orchestrator_turn_budget_nudge(_bash(sid))  # count 2, hits budget
        out = capsys.readouterr().out.strip()
        assert out, "count dimension must still fire when the wall-clock dimension is off"


class TestATurnThatNeverReachedStopDoesNotBleedIntoTheNext:
    """An interrupted turn fires no Stop, so the owner's next prompt re-arms both dimensions."""

    @staticmethod
    def _interrupted_turn(tmp_path: Path, session_id: str) -> Path:
        transcript = tmp_path / "transcript.jsonl"
        working = {"type": "assistant", "message": {"role": "assistant", "content": "working"}}
        transcript.write_text(json.dumps(working) + "\n", encoding="utf-8")
        _set_turn_start(session_id, 5_000.0)
        cursor = state_files.STATE_DIR / f"{session_id}.turn-transcript-cursor"
        cursor.write_text(str(transcript.stat().st_size), encoding="utf-8")
        return transcript

    @staticmethod
    def _append(transcript: Path, role: str, content: str) -> None:
        with transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": role, "message": {"role": role, "content": content}}) + "\n")

    def test_a_prompt_typed_since_the_last_tool_call_opens_a_fresh_turn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _budgets(monkeypatch, count=1000, wall_clock=60)
        sid = "sess-interrupted"
        monkeypatch.setattr(turn_clock.time, "monotonic", lambda: 10_000.0)
        transcript = self._interrupted_turn(tmp_path, sid)
        self._append(transcript, "user", "carry on")

        handle_orchestrator_turn_budget_nudge({**_bash(sid), "transcript_path": str(transcript)})

        assert capsys.readouterr().out.strip() == "", "the interrupted turn's clock ran on into the new one"

    def test_a_turn_with_no_new_prompt_keeps_its_clock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _budgets(monkeypatch, count=1000, wall_clock=60)
        sid = "sess-long-turn"
        monkeypatch.setattr(turn_clock.time, "monotonic", lambda: 10_000.0)
        transcript = self._interrupted_turn(tmp_path, sid)
        self._append(transcript, "assistant", "still working")

        handle_orchestrator_turn_budget_nudge({**_bash(sid), "transcript_path": str(transcript)})

        assert "responsiveness" in _model_visible_nudge(capsys.readouterr().out).lower()


class TestTurnResetReArmsBothDimensions:
    def test_reset_clears_turn_start_and_nudge_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sid = "sess-reset"
        _set_turn_start(sid, 123.0)
        (state_files.STATE_DIR / f"{sid}.{main_thread_budget._TURN_NUDGED_SUFFIX}").write_text("1", encoding="utf-8")
        handle_reset_turn_tool_budget({"session_id": sid})
        assert not (state_files.STATE_DIR / f"{sid}.{main_thread_budget._TURN_START_SUFFIX}").exists()
        assert not (state_files.STATE_DIR / f"{sid}.{main_thread_budget._TURN_NUDGED_SUFFIX}").exists()
