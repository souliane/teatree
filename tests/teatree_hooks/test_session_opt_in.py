"""The factory hook set is opt-in per attended session; the factory's Agent-SDK lane keeps every hook.

Each test runs the REAL hook commands the manifests register, as the harness would: a shell
command with its tree root expanded, the payload on stdin, the lane in the env.
"""
# test-path: cross-cutting — drives the hook scripts; the one teatree import is the settings template's root token.

import json
import subprocess
import sys
from pathlib import Path

import pytest

from hooks.scripts.session_opt_in import opt_in_requested, plugin_on_for_payload
from teatree.llm.claude_settings_template import TREE_ROOT_TOKEN
from tests._test_home import home_under

pytestmark = pytest.mark.real_session_opt_in

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
CLAUDE_MANIFEST = PLUGIN_ROOT / "hooks" / "factory-hooks.json"
ROUTER = PLUGIN_ROOT / "hooks" / "scripts" / "hook_router.py"

INTERACTIVE_CLI = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}
SDK = {"CLAUDE_CODE_ENTRYPOINT": "sdk-py", "CLAUDE_AGENT_SDK_VERSION": "0.1.0"}

#: Commands a gate refuses in a live session; a never-opted-in session runs every one untouched.
REFUSED_WHEN_LIVE = (
    "git add -A",
    "git commit -m 'feat: x' -m 'Co-Authored-By: Claude <noreply@anthropic.com>'",
    "kill -9 12345",
)


def _commands(manifest: Path) -> list[tuple[str, str]]:
    hooks = json.loads(manifest.read_text(encoding="utf-8"))["hooks"]
    found = {
        (event, hook["command"].replace(TREE_ROOT_TOKEN, str(PLUGIN_ROOT)))
        for event, entries in hooks.items()
        for entry in entries
        for hook in entry["hooks"]
    }
    return sorted(found)


def _payload(event: str, session: str, cwd: Path) -> dict:
    base = {"session_id": session, "hook_event_name": event, "cwd": str(cwd), "transcript_path": str(cwd / "t.jsonl")}
    by_event = {
        "PreToolUse": {"tool_name": "Bash", "tool_input": {"command": "git add -A"}},
        "PostToolUse": {"tool_name": "Skill", "tool_input": {"skill": "t3:code"}, "tool_response": {}},
        "SessionStart": {"source": "startup"},
        "Stop": {"stop_hook_active": False},
        "SubagentStop": {"stop_hook_active": False, "agent_id": "a1"},
        "SessionEnd": {"reason": "exit"},
        "PreCompact": {"trigger": "auto"},
        "TaskCreated": {"task_subject": "x", "task_description": "y"},
        "InstructionsLoaded": {"skills": [{"name": "t3:code"}]},
    }
    return base | by_event.get(event, {})


@pytest.fixture
def box(tmp_path: Path) -> Path:
    (tmp_path / "repo").mkdir()
    home_under(tmp_path)
    return tmp_path


def _env(box: Path, lane: dict[str, str]) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(box / "home"),
        "T3_HOOK_STATE_DIR": str(box / "state"),
        "T3_HOOK_PYTHON": sys.executable,
        "CLAUDE_PLUGIN_ROOT": str(PLUGIN_ROOT),
        **lane,
    }


def _run(command: str, payload: dict, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        timeout=120,
        check=False,
    )


def _router(event: str, payload: dict, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return _run(f"{sys.executable} {ROUTER} --event {event}", payload, env, cwd)


def _session_files(box: Path, session: str) -> list[str]:
    state = box / "state"
    return sorted(path.name for path in state.glob(f"{session}.*")) if state.is_dir() else []


def _is_deny(result: subprocess.CompletedProcess[str]) -> bool:
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return False
    return payload.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


@pytest.mark.parametrize(("event", "command"), _commands(CLAUDE_MANIFEST))
def test_a_never_opted_in_claude_session_gets_nothing_from_any_registered_hook(
    event: str, command: str, box: Path
) -> None:
    result = _run(command, _payload(event, "fresh", box / "repo"), _env(box, INTERACTIVE_CLI), box / "repo")

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert _session_files(box, "fresh") == []


@pytest.mark.parametrize("command", REFUSED_WHEN_LIVE)
def test_a_never_opted_in_session_runs_what_a_live_session_is_refused(command: str, box: Path) -> None:
    payload = _payload("PreToolUse", "fresh", box / "repo") | {"tool_input": {"command": command}}

    attended = _router("PreToolUse", payload, _env(box, INTERACTIVE_CLI), box / "repo")
    factory = _router("PreToolUse", payload | {"session_id": "sdk"}, _env(box, SDK), box / "repo")

    assert (attended.returncode, attended.stdout) == (0, "")
    assert factory.returncode == 2
    assert _is_deny(factory)


def test_loading_a_lifecycle_skill_turns_nothing_on(box: Path) -> None:
    env, repo = _env(box, INTERACTIVE_CLI), box / "repo"
    _router("PostToolUse", _payload("PostToolUse", "colleague", repo), env, repo)
    _router("InstructionsLoaded", _payload("InstructionsLoaded", "colleague", repo), env, repo)

    result = _router("PreToolUse", _payload("PreToolUse", "colleague", repo), env, repo)

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert _session_files(box, "colleague") == []


@pytest.mark.parametrize(
    ("event", "loads_interactive"),
    [
        ("PostToolUse", {"tool_name": "Skill", "tool_input": {"skill": "t3:interactive"}}),
        ("InstructionsLoaded", {"skills": [{"name": "interactive"}]}),
    ],
)
def test_loading_interactive_turns_the_plugin_on_for_that_session_only(
    event: str, loads_interactive: dict, box: Path
) -> None:
    env, repo = _env(box, INTERACTIVE_CLI), box / "repo"
    _router(event, _payload(event, "owner", repo) | loads_interactive, env, repo)

    owner = _router("PreToolUse", _payload("PreToolUse", "owner", repo), env, repo)
    other = _router("PreToolUse", _payload("PreToolUse", "other", repo), env, repo)

    assert owner.returncode == 2
    assert _is_deny(owner)
    assert (other.returncode, other.stdout) == (0, "")


def test_reading_the_interactive_skill_file_is_not_an_opt_in(box: Path) -> None:
    env, repo = _env(box, INTERACTIVE_CLI), box / "repo"
    read = {"tool_name": "Read", "tool_input": {"file_path": str(PLUGIN_ROOT / "skills/interactive/SKILL.md")}}
    _router("PostToolUse", _payload("PostToolUse", "reader", repo) | read, env, repo)

    result = _router("PreToolUse", _payload("PreToolUse", "reader", repo), env, repo)

    assert (result.returncode, result.stdout) == (0, "")


def test_the_factory_sdk_lane_keeps_its_gates(box: Path) -> None:
    env = _env(box, SDK)

    result = _router("PreToolUse", _payload("PreToolUse", "worker", box / "repo"), env, box / "repo")

    assert result.returncode == 2
    assert _is_deny(result)


@pytest.mark.parametrize(
    ("event", "data", "requested"),
    [
        ("PostToolUse", {"tool_name": "Skill", "tool_input": {"skill": "/t3:interactive"}}, True),
        ("PostToolUse", {"tool_name": "Skill", "tool_input": {"skill": "t3:code"}}, False),
        ("PostToolUse", {"tool_name": "Skill", "tool_input": "t3:interactive"}, False),
        ("PostToolUse", {"tool_name": "Bash", "tool_input": {"skill": "t3:interactive"}}, False),
        ("InstructionsLoaded", {"skills": ["t3:interactive"]}, True),
        ("InstructionsLoaded", {"skills": "t3:interactive"}, False),
        ("PreToolUse", {"tool_name": "Skill", "tool_input": {"skill": "t3:interactive"}}, False),
    ],
)
def test_only_loading_interactive_requests_the_opt_in(event: str, data: dict, *, requested: bool) -> None:
    assert opt_in_requested(event, data) is requested


@pytest.mark.parametrize(("raw", "live"), [("not json", False), ("[]", False), ('{"session_id": 7}', False)])
def test_an_unreadable_payload_leaves_an_attended_session_inert(
    raw: str, *, live: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name, value in INTERACTIVE_CLI.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CLAUDE_AGENT_SDK_VERSION", raising=False)
    monkeypatch.setenv("T3_HOOK_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("FACTORY_CLAUDE_STATUSLINE_STATE_DIR", raising=False)

    assert plugin_on_for_payload(raw) is live


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("echo 'open", "unterminated quote"),
        ("echo tail\\", "unfinished escape"),
        ("echo $(echo", "unfinished here-document or substitution"),
        ("cat <<END\ntext", "unfinished here-document"),
        (r"printf '%s' $'\cß'", "invalid ANSI-C control escape"),
    ],
)
def test_a_live_hook_refuses_an_unreadable_command(command: str, reason: str, box: Path) -> None:
    repo = box / "repo"
    payload = _payload("PreToolUse", "worker", repo) | {"tool_input": {"command": command}}
    result = _router("PreToolUse", payload, _env(box, SDK), repo)

    assert result.returncode == 2
    decision = json.loads(result.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    message = decision["permissionDecisionReason"]
    assert message.startswith("Unreadable shell command: ")
    assert reason in message
    assert result.stderr == ""


def test_a_live_hook_allows_a_left_shift_in_an_arithmetic_command(box: Path) -> None:
    repo = box / "repo"
    payload = _payload("PreToolUse", "worker", repo) | {"tool_input": {"command": "(( 1 << (2 + 1) ))"}}

    result = _router("PreToolUse", payload, _env(box, SDK), repo)

    assert (result.returncode, result.stdout) == (0, "")
