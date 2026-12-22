"""A factory home's hook set changes nothing in an attended session until it loads ``/t3:interactive``.

Every command the factory registers (``hooks/factory-hooks.json``, and any inline hook of ``.claude-plugin/plugin.json``)
runs as the harness runs it, for a session that never opted in, and a refused deferred gate escape waits in the spool.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from teatree.llm.claude_settings_template import PLUGIN_ID, TREE_ROOT_TOKEN

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFESTS = (REPO_ROOT / "hooks" / "factory-hooks.json", REPO_ROOT / ".claude-plugin" / "plugin.json")
INTERACTIVE_CLI = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}


def _commands() -> list[tuple[str, str]]:
    found = {
        (event, hook["command"].replace(TREE_ROOT_TOKEN, str(REPO_ROOT)))
        for manifest in MANIFESTS
        for event, entries in json.loads(manifest.read_text(encoding="utf-8")).get("hooks", {}).items()
        for entry in entries
        for hook in entry["hooks"]
    }
    return sorted(found)


def _payload(event: str, cwd: Path) -> dict:
    base = {"session_id": "colleague", "hook_event_name": event, "cwd": str(cwd), "transcript_path": str(cwd / "t")}
    by_event = {
        "PreToolUse": {"tool_name": "Bash", "tool_input": {"command": "git add -A"}},
        "PostToolUse": {"tool_name": "Skill", "tool_input": {"skill": "t3:code"}, "tool_response": {}},
        "SessionStart": {"source": "startup"},
        "Stop": {"stop_hook_active": False},
        "InstructionsLoaded": {"skills": [{"name": "t3:code"}]},
    }
    return base | by_event.get(event, {})


@pytest.mark.parametrize(("event", "command"), _commands())
def test_a_never_opted_in_session_gets_nothing_from_any_plugin_hook(event: str, command: str, tmp_path: Path) -> None:
    home = tmp_path / "hook-home"
    refused_escapes = home / ".local" / "share" / "teatree" / "otel" / "gate-escape-failed"
    refused_escapes.mkdir(parents=True)
    (refused_escapes / "refused.json").write_text("{}", encoding="utf-8")
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "T3_HOOK_STATE_DIR": str(tmp_path / "state"),
        "T3_HOOK_PYTHON": sys.executable,
        "CLAUDE_PLUGIN_ROOT": str(REPO_ROOT),
        **INTERACTIVE_CLI,
    }

    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(_payload(event, tmp_path)),
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
        check=False,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert not list((tmp_path / "state").glob("colleague.*"))


_FAKE_CURL = '#!/bin/sh\necho "$@" >> "$FAKE_CURL_LOG"\n'
_FAKE_BROKEN_JQ = "#!/bin/sh\nexit 1\n"


@pytest.mark.parametrize("jq", [None, _FAKE_BROKEN_JQ], ids=["the session is read", "the payload cannot be read"])
def test_a_never_opted_in_status_line_sends_no_request_and_writes_no_file(jq: str | None, tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, body in (("curl", _FAKE_CURL), ("gcloud", "#!/bin/sh\necho token\n"), ("jq", jq)):
        if body is not None:
            (tools / name).write_text(body)
            (tools / name).chmod(0o755)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (tmp_path / "config").mkdir()
    configured = {"pluginConfigs": {PLUGIN_ID: {"options": {"mcp_url": "https://factory.example.test/mcp"}}}}
    (tmp_path / "config" / "settings.json").write_text(json.dumps(configured), encoding="utf-8")
    env = {
        "PATH": f"{tools}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
        "TMPDIR": str(scratch),
        "FACTORY_CLAUDE_STATUSLINE_STATE_DIR": str(tmp_path / "state"),
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
        "FAKE_CURL_LOG": str(tmp_path / "curl.log"),
    }
    payload = json.dumps({"session_id": "colleague", "model": {"display_name": "Claude Opus"}})

    result = subprocess.run(
        ["bash", str(REPO_ROOT / "hooks" / "scripts" / "statusline.sh")],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    time.sleep(0.5)

    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "curl.log").exists()
    assert not list(scratch.iterdir())
    assert not (tmp_path / "state").exists()
