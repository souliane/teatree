# test-path: cross-cutting
"""Golden corpus for orchestrator responsiveness — symmetric never-lockout guard.

The orchestrator (MAIN agent) stays responsive only if it (a) never ties its
session up in a long foreground OPERATION and (b) never grinds through a long
TURN of many tool calls before yielding to the user.
:func:`handle_orchestrator_turn_budget_nudge` is the soft once-per-turn yield nudge,
fired by a tool-call count, by wall-clock, or by a heavy foreground command, which
is never refused.

This corpus pins BOTH failure dimensions through the REAL functions.

REMIND — foreground heavy work is reminded, never refused. A regression here is a
BYPASS (foreground grind slips through unremarked) or a refusal of heavy work
nobody asked for.
"""

import contextlib
import io
import json
from pathlib import Path

import pytest

import hooks.scripts.hook_router as router
from hooks.scripts import main_thread_budget, state_files
from hooks.scripts.cache_wait_advisory import handle_warn_cache_wait
from hooks.scripts.heavy_main_agent_bash import _HEAVY_BASH_RE, is_heavy_main_agent_bash
from hooks.scripts.main_thread_budget import handle_orchestrator_turn_budget_nudge, handle_reset_turn_tool_budget


def _model_visible_nudge(stdout: str) -> str:
    """The nudge as Claude Code reads it: ONE object, nested under ``hookSpecificOutput`` for PreToolUse."""
    payload = json.loads(stdout)
    assert set(payload) == {"hookSpecificOutput"}
    assert payload["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    return payload["hookSpecificOutput"]["additionalContext"]


@pytest.fixture(autouse=True)
def clean_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``Path.home`` at a clean tmp dir; with no control DB URL every gate runs at its default.

    The dev's real DB-home config store may switch a gate off or set a
    non-default turn budget, so the corpus exercises the protective defaults.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    return home


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the per-session state dir at a fresh tmp dir per test."""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(state_files, "STATE_DIR", state)
    return state


def _main_bash(command: str, *, run_in_background: bool | None = None) -> dict:
    tool_input: dict = {"command": command}
    if run_in_background is not None:
        tool_input["run_in_background"] = run_in_background
    return {"tool_name": "Bash", "tool_input": tool_input, "session_id": "s-corpus"}


def _main_tool(tool_name: str, **tool_input: object) -> dict:
    return {"tool_name": tool_name, "tool_input": tool_input, "session_id": "s-corpus"}


# ── MUST-ALLOW: orchestration vocabulary is never blocked ───────────────────────

# Pure-orchestration tools — dispatch, the task ledger, asking/talking to the
# user, skill loads. The boundary gate must pass them through untouched.
#
_MUST_ALLOW_ORCHESTRATION_TOOLS = [
    "AskUserQuestion",
    "SendMessage",
    "Task",
    "TaskCreate",
    "TaskUpdate",
    "TaskList",
    "TaskGet",
    "Skill",
    "Read",
    "Grep",
    "Glob",
    "Edit",
    "Write",
    "NotebookEdit",
]

# Quick orientation / status Bash the orchestrator routinely needs.
# Read-only git, a targeted/single test run, and the orchestration
# vocabulary all stay ALLOWED — only a foreground heavy OPERATION
# (whole-suite test, ``git push``) is gated.
_MUST_ALLOW_BASH = [
    "git status",
    "git log --oneline -5",
    "git diff --stat",
    "git diff",
    "git show HEAD",
    "git fetch origin",
    # A bounded ``git push`` (small branch, seconds) is a fast op,
    # not the full-suite wedge; never gate it.
    "git push",
    "git push origin HEAD",
    "git push -u origin feature",
    "git push --force-with-lease origin feature",
    "cat src/teatree/config.py",
    "grep -rn TODO src/",
    "rg pattern src/",
    "ls -la",
    "gh pr view 42 --json state",
    "glab mr list",
    "t3 teatree worktree status",
    "t3 loop status",
    "t3 teatree followup sync",
    "t3 teatree gate disable",
    # A single / targeted pytest run is cheap; never gate it.
    "pytest -k test_foo",
    "pytest tests/x.py::Test::test_z",
    "pytest path/to/test_file.py",
    "uv run pytest -k test_foo",
    'pytest -k "foo or bar"',
    "uv run pytest --no-cov -q tests/test_orchestrator_responsiveness_corpus.py",
]


_HEAVY_LEAD = "[orchestrator-responsiveness] This command looks long-running."
_HEAVY_FOREGROUND_BASH = [
    "uv run pytest",
    "uv run pytest --no-cov -q",
    # Bare / whole-suite / directory pytest is the gated shape.
    "pytest",
    "pytest tests/",
    "tox -e py312",
    "t3 teatree run backend",
    "t3 myapp e2e smoke",
    "npx playwright test",
    "npm run build",
    "npm install",
    "uv sync",
    "docker compose up -d",
    "make all",
    "sleep 600",
    "find . -name '*.py' -exec grep -l TODO {} ;",
    "ls -laR /Users/dev/workspace",
]


class TestForegroundHeavyWorkIsRemindedNeverRefused:
    @pytest.mark.parametrize("command", _HEAVY_FOREGROUND_BASH)
    def test_foreground_heavy_bash_is_heavy_but_never_refused(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_bash(command)) is True

    @pytest.mark.parametrize("command", _HEAVY_FOREGROUND_BASH)
    def test_foreground_heavy_bash_gets_the_reminder(self, command: str, capsys: pytest.CaptureFixture[str]) -> None:
        handle_orchestrator_turn_budget_nudge(_main_bash(command))
        assert _model_visible_nudge(capsys.readouterr().out).startswith(_HEAVY_LEAD)

    @pytest.mark.parametrize("command", _HEAVY_FOREGROUND_BASH)
    def test_same_heavy_bash_in_background_is_not_heavy(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_bash(command, run_in_background=True)) is False


# A bounded ``git push`` is a fast op, not a full-suite wedge; it
# must NOT be gated. Read-only git is likewise never gated.
_GIT_PUSH_ALLOW = [
    "git push",
    "git push origin HEAD",
    "git push -u origin feature",
    "git push --force-with-lease origin feature",
    "git push --force",
    "git push --help",
    "git push -h",
]
_READONLY_GIT_ALLOW = [
    "git status",
    "git log --oneline -5",
    "git diff",
    "git show HEAD",
    "git fetch origin",
    "git fetch --all --prune",
    "git commit -m 'push the button'",
    "git branch push-fix",
    "git checkout -b fix-push",
]
# A single/targeted pytest run is allowed; only the whole suite
# (and a directory arg) is gated.
_TARGETED_PYTEST_ALLOW = [
    "pytest -k test_foo",
    "pytest tests/x.py::Test::test_z",
    "pytest path/to/test_file.py",
    "uv run pytest -k test_foo",
    'pytest -k "foo or bar"',
    "python -m pytest tests/test_x.py",
    "pytest tests/test_x.py::test_y",
    "uvx pytest tests/test_x.py",
]
_WHOLE_SUITE_PYTEST_DENY = [
    "pytest",
    "pytest -q",
    "pytest tests/",
    "uv run pytest",
    "uv run pytest --no-cov -q",
    "python -m pytest tests/",
    "poetry run pytest",
    "uvx pytest",
    "uvx pytest tests/",
]


class TestGitPushBoundary:
    """A bounded ``git push`` is a fast op the orchestrator may run inline.

    A small-branch push is seconds, not a full test suite; the gate targets
    genuinely long/unbounded work, not bounded network/discovery ops. Both
    ``git push`` (and its ``--force*``/``--help`` variants) and read-only git
    pass in the foreground main agent, and the heavy denylist no longer matches
    the push verb.
    """

    @pytest.mark.parametrize("command", _GIT_PUSH_ALLOW)
    def test_foreground_git_push_allowed(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_bash(command)) is False

    @pytest.mark.parametrize("command", _READONLY_GIT_ALLOW)
    def test_readonly_git_never_gated(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_bash(command)) is False

    @pytest.mark.parametrize("command", _GIT_PUSH_ALLOW)
    def test_heavy_regex_no_longer_matches_git_push(self, command: str) -> None:
        # The push arm is retired: the heavy denylist must not match a
        # bare ``git push`` command any more.
        assert _HEAVY_BASH_RE.search(command) is None


class TestTargetedPytestAllowed:
    """A single/targeted pytest run is allowed; only the suite denies.

    The pre-fix ``_PYTEST_VERB_RE`` matched the bare verb, so ``pytest -k
    <expr>`` and ``pytest path::Test::test`` over-blocked. The fix exempts
    a targeted run (``-k``/``::``/specific ``*.py`` file) while keeping a
    bare/whole-suite ``pytest`` and ``pytest <dir>/`` gated.
    """

    @pytest.mark.parametrize("command", _TARGETED_PYTEST_ALLOW)
    def test_targeted_pytest_allowed(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_bash(command)) is False

    @pytest.mark.parametrize("command", _WHOLE_SUITE_PYTEST_DENY)
    def test_whole_suite_pytest_denied(self, command: str) -> None:
        assert is_heavy_main_agent_bash(_main_bash(command)) is True

    def test_targeted_pytest_with_other_heavy_arm_still_denied(self) -> None:
        # A targeted pytest does NOT vouch for a chained heavy command.
        assert is_heavy_main_agent_bash(_main_bash("pytest -k foo && npm install")) is True

    def test_chained_targeted_then_whole_suite_denied(self) -> None:
        # Every pytest segment must be targeted; a trailing bare suite denies.
        assert is_heavy_main_agent_bash(_main_bash("pytest -k foo ; pytest")) is True


class TestTurnBudgetNudge:
    def test_nudge_never_denies(self) -> None:
        # Advisory handlers return ``None`` — never a deny verdict.
        assert handle_orchestrator_turn_budget_nudge(_main_tool("Read", file_path="x.py")) is None

    def test_no_nudge_below_budget(self, capsys: pytest.CaptureFixture[str]) -> None:
        for _ in range(24):
            handle_orchestrator_turn_budget_nudge(_main_tool("Read", file_path="x.py"))
        assert capsys.readouterr().out.strip() == ""

    def test_nudge_fires_once_at_budget(self, capsys: pytest.CaptureFixture[str]) -> None:
        for _ in range(25):
            handle_orchestrator_turn_budget_nudge(_main_tool("Read", file_path="x.py"))
        nudge = _model_visible_nudge(capsys.readouterr().out)
        assert "orchestrator-responsiveness" in nudge
        assert "YIELD" in nudge

    def test_nudge_fires_only_once_per_turn(self, capsys: pytest.CaptureFixture[str]) -> None:
        for _ in range(40):
            handle_orchestrator_turn_budget_nudge(_main_tool("Read", file_path="x.py"))
        # Exactly one JSON object emitted across the whole over-budget turn.
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
        assert len(lines) == 1

    def test_reset_rearms_the_nudge_next_turn(self, capsys: pytest.CaptureFixture[str]) -> None:
        for _ in range(25):
            handle_orchestrator_turn_budget_nudge(_main_tool("Read", file_path="x.py"))
        capsys.readouterr()  # drain the first nudge
        handle_reset_turn_tool_budget({"session_id": "s-corpus"})
        for _ in range(25):
            handle_orchestrator_turn_budget_nudge(_main_tool("Read", file_path="x.py"))
        assert _model_visible_nudge(capsys.readouterr().out)

    def test_orchestration_calls_do_not_count_toward_budget(self, capsys: pytest.CaptureFixture[str]) -> None:
        # 100 AskUserQuestion / dispatch calls never count and never nudge:
        # yielding to the user is itself orchestration.
        for _ in range(100):
            handle_orchestrator_turn_budget_nudge(_main_tool("AskUserQuestion"))
            handle_orchestrator_turn_budget_nudge(_main_tool("Task"))
        assert capsys.readouterr().out.strip() == ""

    def test_subagent_calls_are_exempt(self, capsys: pytest.CaptureFixture[str]) -> None:
        sub = {
            "tool_name": "Read",
            "tool_input": {"file_path": "x.py"},
            "session_id": "s-corpus",
            "agent_id": "a4ad83956ff699aaa",
        }
        for _ in range(100):
            handle_orchestrator_turn_budget_nudge(sub)
        assert capsys.readouterr().out.strip() == ""

    def test_a_lower_budget_is_respected(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(main_thread_budget, "ORCHESTRATOR_TURN_BUDGET", 5)
        for _ in range(4):
            handle_orchestrator_turn_budget_nudge(_main_tool("Read", file_path="x.py"))
        assert capsys.readouterr().out.strip() == ""
        handle_orchestrator_turn_budget_nudge(_main_tool("Read", file_path="x.py"))
        assert _model_visible_nudge(capsys.readouterr().out)

    def test_missing_session_id_is_a_no_op(self, capsys: pytest.CaptureFixture[str]) -> None:
        for _ in range(50):
            handle_orchestrator_turn_budget_nudge({"tool_name": "Read", "tool_input": {}})
        assert capsys.readouterr().out.strip() == ""


class TestWiredInChains:
    def test_reset_handler_wired_first_at_turn_end(self) -> None:
        assert router._HANDLERS["Stop"][0] is handle_reset_turn_tool_budget

    def test_the_non_denying_emitters_are_wired_last_in_pretooluse(self) -> None:
        # Last so they only print additionalContext on a non-denied call (a
        # deny earlier in the chain short-circuits before they run); the
        # cache-wait advisory yields to the nudge, so a call writes one object.
        chain = router._HANDLERS["PreToolUse"]
        assert chain[-2:] == [handle_orchestrator_turn_budget_nudge, handle_warn_cache_wait]


class TestTheRouterWritesOneModelVisibleObject:
    """What reaches Claude Code is the router's whole stdout for the call, so it must be ONE valid object."""

    @staticmethod
    def _over_budget_call(
        command: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        **payload_fields: object,
    ) -> str:
        budget = main_thread_budget.ORCHESTRATOR_TURN_BUDGET
        (state_files.STATE_DIR / f"s-corpus.{main_thread_budget._TURN_TOOL_COUNT_SUFFIX}").write_text(
            str(budget - 1), encoding="utf-8"
        )
        payload = {**_main_tool("Bash", command=command), "hook_event_name": "PreToolUse", **payload_fields}
        monkeypatch.setattr("sys.argv", ["hook_router.py", "--event", "PreToolUse"])
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        with contextlib.suppress(SystemExit):
            router.main()
        return capsys.readouterr().out

    def test_the_nudge_on_an_allowed_call_is_the_nested_pretooluse_context(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stdout = self._over_budget_call("ls", monkeypatch, capsys)

        assert "orchestrator-responsiveness" in _model_visible_nudge(stdout)

    def test_a_denied_over_budget_call_carries_the_deny_alone(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stdout = self._over_budget_call("git add -A", monkeypatch, capsys)

        decision = json.loads(stdout)["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"
        assert "additionalContext" not in decision

    def test_an_over_budget_heavy_command_writes_the_nudge_as_its_one_object(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stdout = self._over_budget_call("uv run pytest", monkeypatch, capsys)

        assert "orchestrator-responsiveness" in _model_visible_nudge(stdout)

    def test_a_heavy_command_under_budget_writes_the_heavy_nudge_as_its_one_object(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = {**_main_tool("Bash", command="uv run pytest"), "hook_event_name": "PreToolUse"}
        monkeypatch.setattr("sys.argv", ["hook_router.py", "--event", "PreToolUse"])
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        with contextlib.suppress(SystemExit):
            router.main()

        assert _model_visible_nudge(capsys.readouterr().out).startswith(_HEAVY_LEAD)

    def test_an_over_budget_cache_expiring_wait_still_writes_one_object(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        transcript = tmp_path / "transcript.jsonl"
        usage = {"input_tokens": 60_000}
        transcript.write_text(json.dumps({"type": "assistant", "message": {"usage": usage}}) + "\n", encoding="utf-8")
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
        monkeypatch.setenv("CLAUDECODE", "1")
        monkeypatch.delenv("CLAUDE_AGENT_SDK_VERSION", raising=False)

        stdout = self._over_budget_call("gh run watch 1", monkeypatch, capsys, transcript_path=str(transcript))

        assert "orchestrator-responsiveness" in _model_visible_nudge(stdout)
