"""``t3 agent`` forces no model, effort or permission mode on an interactive Claude session."""

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.agents import permission_modes
from tests._control_store import ControlStore

_RETIRED_SESSION_ROWS = {
    "agent_session_model": "opus",
    "agent_session_effort": "max",
    "agent_session_permission_mode": "plan",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    monkeypatch.delenv("T3_AGENT_SESSION_PERMISSION_MODE", raising=False)


def test_only_the_headless_task_launch_names_the_unattended_mode_in_the_cli() -> None:
    src = Path(__file__).resolve().parents[2] / "src" / "teatree" / "cli"
    naming = {
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if any(
            isinstance(node, ast.Attribute) and node.attr == "UNATTENDED"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }

    assert naming == {"agent.py"}


def _invoke_agent(tmp_path: Path, *, task: str = "") -> tuple[subprocess.CompletedProcess[str], list[str] | None]:
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\nname = 'pin-test'\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['T3_TEST_CLAUDE_ARGV']).write_text(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    claude.chmod(0o755)
    argv_file = tmp_path / "claude-argv.json"
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        PYTHONPATH=f"{repo_root / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}",
        T3_TEST_CLAUDE_ARGV=str(argv_file),
        XDG_DATA_HOME=str(tmp_path / "xdg-data"),
    )
    for key in ("T3_OVERLAY_NAME", "ANTHROPIC_BASE_URL", "DJANGO_SETTINGS_MODULE", "FACTORY_SRC_DIR"):
        env.pop(key, None)
    command = [str(Path(sys.executable).with_name("t3")), "agent"]
    if task:
        command.append(task)
    result = subprocess.run(command, cwd=project, env=env, capture_output=True, text=True, check=False)
    argv = json.loads(argv_file.read_text(encoding="utf-8")) if argv_file.exists() else None
    return result, argv


@pytest.mark.integration
class TestInteractiveAgentForcesNothing:
    def test_stored_rows_of_the_retired_session_keys_add_no_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control_store: ControlStore
    ) -> None:
        control_store.set_settings(_RETIRED_SESSION_ROWS)
        monkeypatch.setenv("T3_AGENT_SESSION_PERMISSION_MODE", "plan")
        result, argv = _invoke_agent(tmp_path)

        assert result.returncode == 0, result.stderr
        assert argv is not None
        assert not {"--model", "--effort", "--permission-mode"} & set(argv)

    def test_task_run_pins_only_the_unattended_mode(self, tmp_path: Path, control_store: ControlStore) -> None:
        control_store.set_settings(_RETIRED_SESSION_ROWS)
        result, argv = _invoke_agent(tmp_path, task="fix bug")

        assert result.returncode == 0, result.stderr
        assert argv is not None
        assert argv.count("--permission-mode") == 1
        assert argv[argv.index("--permission-mode") + 1] == permission_modes.UNATTENDED
        assert "--model" not in argv
        assert "--effort" not in argv
