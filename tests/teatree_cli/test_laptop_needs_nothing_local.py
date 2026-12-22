"""What a laptop installs calls no `t3` command and starts no factory: it reaches the factory through the remote MCP.

The surface is everything the Claude Code and Codex plugins put on a laptop, plus the status line the interactive
skill installs there. The plugin registers no hook, so no teatree Python runs there; only a factory home registers the
hook set (docs/plugins.md § "The factory hook set").

Nor does anything the factory ships pull, reinstall or repair a factory clone in place, or reach a local factory
container: no command, no doctor remedy, no skill or doc line. The image is the unit of change.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.boot.agent_home import AgentHome
from teatree.cli import app
from teatree.utils.run import run_allowed_to_fail

_ROOT = Path(__file__).resolve().parents[2]
_JSON_SURFACES = (
    ".claude-plugin/plugin.json",
    ".claude-plugin/marketplace.json",
    ".mcp.json",
    ".agents/plugins/marketplace.json",
)
_SHELL_SURFACES = (
    "hooks/scripts/statusline.sh",
    "hooks/scripts/statusline_factory.sh",
    "hooks/scripts/statusline_setup.sh",
    "hooks/scripts/mcp_sign_in_header.sh",
)
_RUNS_T3 = re.compile(r"(?:^|[;&|(]|\$\(|&&|\|\||\bexec\s+|\bcommand\s+|\buv run\s+)\s*t3\s+[\w<-]")
_STARTS_A_FACTORY = re.compile(
    r"docker\s+compose|compose\s+up|\bworker\s+(?:start|restart)\b|worker_supervisor|deploy/(?:gcp/)?t3\b"
)


def _strings(node: object) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [text for key, value in node.items() for text in (*_strings(key), *_strings(value))]
    if isinstance(node, list):
        return [text for item in node for text in _strings(item)]
    return []


def _code_lines(script: str) -> list[str]:
    return [line for line in script.splitlines() if not line.lstrip().startswith("#")]


def local_dependencies(texts: list[str]) -> list[str]:
    return [text for text in texts if _RUNS_T3.search(text) or _STARTS_A_FACTORY.search(text)]


def _surface_texts(root: Path) -> dict[str, list[str]]:
    texts = {name: _strings(json.loads((root / name).read_text("utf-8"))) for name in _JSON_SURFACES}
    texts |= {name: _code_lines((root / name).read_text("utf-8")) for name in _SHELL_SURFACES}
    return texts


def test_nothing_a_laptop_installs_runs_t3_or_starts_a_factory() -> None:
    found = {name: hits for name, texts in _surface_texts(_ROOT).items() if (hits := local_dependencies(texts))}

    assert found == {}


@pytest.mark.parametrize(
    "planted",
    [
        "t3 mcp serve --interactive",
        "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/run-hook.sh x.py && t3 doctor check",
        "token=$(t3 secrets get x)",
        "uv run t3 worker status",
        "docker compose up -d worker",
        "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/run-hook.sh worker_supervisor.py --event SessionStart",
    ],
)
def test_a_planted_local_dependency_is_found(planted: str) -> None:
    assert local_dependencies(["gcloud auth print-identity-token", planted]) == [planted]


def test_a_mention_of_t3_in_a_message_is_not_a_call() -> None:
    assert local_dependencies(["printf 'the \\`t3 worker\\` is not refreshing it'", "t3-master: you"]) == []


def plugin_hook_commands(root: Path) -> list[str]:
    """Every hook command Claude Code loads from the plugin at *root*: its default hook file and its manifest's own."""
    manifest = json.loads((root / ".claude-plugin/plugin.json").read_text("utf-8")).get("hooks", {})
    named = [manifest] if isinstance(manifest, str) else manifest if isinstance(manifest, list) else []
    sources = [manifest] if isinstance(manifest, dict) else []
    sources += [
        json.loads(path.read_text("utf-8"))["hooks"]
        for path in (root / "hooks/hooks.json", *(root / name for name in named))
        if path.is_file()
    ]
    return [
        hook["command"]
        for hooks in sources
        for entries in hooks.values()
        for entry in entries
        for hook in entry["hooks"]
    ]


def test_the_plugin_a_laptop_installs_registers_no_hook() -> None:
    assert plugin_hook_commands(_ROOT) == []


def test_a_plugin_hook_file_is_found(tmp_path: Path) -> None:
    command = "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/run-hook.sh ${CLAUDE_PLUGIN_ROOT}/hooks/scripts/hook_router.py"
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "t3"}), "utf-8")
    (tmp_path / "hooks").mkdir()
    hooks = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}
    (tmp_path / "hooks/hooks.json").write_text(json.dumps(hooks), "utf-8")

    assert plugin_hook_commands(tmp_path) == [command]


def test_the_factory_home_registers_the_hooks_that_refuse_a_raw_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    AgentHome(echo=print, repo=_ROOT).register_factory_hooks()
    entries = json.loads((home / ".claude/settings.json").read_text("utf-8"))["hooks"]["PreToolUse"]
    (bash_gates,) = [
        hook["command"] for entry in entries if re.fullmatch(entry["matcher"], "Bash") for hook in entry["hooks"]
    ]
    payload = {
        "session_id": "factory-run",
        "hook_event_name": "PreToolUse",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "gh pr merge 5 --squash"},
    }
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "T3_HOOK_STATE_DIR": str(tmp_path / "state"),
        "T3_HOOK_PYTHON": sys.executable,
        "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
    }

    result = subprocess.run(
        ["/bin/sh", "-c", bash_gates],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
        check=False,
    )

    assert "${" not in bash_gates
    assert result.returncode == 2
    assert "out-of-band merge" in json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"]


# What pulls, reinstalls or repairs a factory clone in place, or reaches a local factory container.
_ONLY_A_LAPTOP_CLONE_NEEDS = re.compile(
    r"\bt3 update\b|uv tool install[^`]*(--editable|teatree)|setup --write-automode|FACTORY_DEPLOY_CHECKOUT|deploy/gcp/t3\b"
)
_TEXT_SURFACES = (
    "src",
    "hooks",
    "scripts",
    "skills",
    "docs",
    "deploy",
    "evals",
    "agents",
    "*.md",
    "apm.yml",
    ".claude-plugin",
    ".agents",
    ":!docs/ci-cost",
    ":!docs/mr-categories",
)


def clone_dependencies(lines: list[str]) -> list[str]:
    return [line for line in lines if _ONLY_A_LAPTOP_CLONE_NEEDS.search(line)]


def _shipped_lines() -> list[str]:
    listed = run_allowed_to_fail(["git", "ls-files", "-z", "--", *_TEXT_SURFACES], cwd=_ROOT, expected_codes=(0,))
    lines: list[str] = []
    for name in filter(None, listed.stdout.split("\0")):
        try:
            text = (_ROOT / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        lines += [f"{name}:{number}: {line}" for number, line in enumerate(text.splitlines(), start=1)]
    return lines


def test_no_shipped_text_or_code_updates_a_clone_or_reaches_a_local_factory() -> None:
    lines = _shipped_lines()

    assert any(line.startswith("skills/setup/SKILL.md:") for line in lines), "the control: the scan reads the skills"
    assert clone_dependencies(lines) == []


@pytest.mark.parametrize(
    "planted",
    [
        "Run `t3 update` to pull the latest factory.",
        "uv tool install --editable . --overrides uv-overrides.txt",
        "t3 setup --write-automode --yes",
        'exec "$FACTORY_DEPLOY_CHECKOUT/deploy/gcp/t3" "$@"',
    ],
)
def test_a_planted_clone_dependency_is_found(planted: str) -> None:
    assert clone_dependencies(["t3 doctor check", "uv tool install dslr", planted]) == [planted]


def test_the_cli_has_no_command_that_updates_a_clone() -> None:
    names = {group.name for group in app.registered_groups} | {command.name for command in app.registered_commands}

    assert "update" not in names
    assert "setup" in names, "the control: the walk sees the registered groups"
