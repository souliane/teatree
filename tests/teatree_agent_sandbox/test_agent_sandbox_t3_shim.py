"""Inside a slot `t3` is a shim: local commands run there, bridged ones run in the worker, the rest say why not."""

import json
import os
import shutil
from pathlib import Path

import pytest
import yaml

from teatree.agent_sandbox import bridge_client, slot_tests, t3_shim
from teatree.agent_sandbox.bridge import BRIDGE_DIR_SETTING
from teatree.agent_sandbox.real_t3 import REAL_T3_SETTING
from teatree.config.control_database import REACH_SETTINGS
from teatree.deploy_layout import IMAGE_SRC_DIR, KUBERNETES_DIR, LAUNCHER_DIRECTORY
from tests._agent_sandbox_bridge_kit import running_bridge

REPO = Path(__file__).resolve().parents[2]
AGENT_BIN = REPO / LAUNCHER_DIRECTORY


def _run_pod_path() -> str:
    """The PATH the run pod's manifest sets, with the image's source tree read from this checkout."""
    manifest = REPO / KUBERNETES_DIR / "base" / "podtemplate-agent-run.yaml"
    [container] = yaml.safe_load(manifest.read_text(encoding="utf-8"))["template"]["spec"]["containers"]
    entries = next((entry["value"] for entry in container["env"] if entry["name"] == "PATH"), "").split(":")
    image = Path(IMAGE_SRC_DIR)
    return ":".join(str(REPO / Path(e).relative_to(image)) if Path(e).is_relative_to(image) else e for e in entries)


@pytest.fixture
def real_t3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = tmp_path / "real-t3"
    script.write_text('#!/bin/sh\necho "real t3: $*"\nexit 3\n', encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv(REAL_T3_SETTING, str(script))
    return script


@pytest.mark.usefixtures("real_t3")
class TestTheRoutes:
    def test_a_local_command_runs_the_images_own_t3_and_returns_its_status(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status = t3_shim.main(["teatree", "tool", "verify-gates"])

        assert status == 3
        assert capfd.readouterr().out.strip() == "real t3: teatree tool verify-gates"

    def test_a_command_nobody_listed_runs_the_images_own_t3(self, capfd: pytest.CaptureFixture[str]) -> None:
        status = t3_shim.main(["teatree", "nothing", "listed"])

        assert status == 3
        assert capfd.readouterr().out.strip() == "real t3: teatree nothing listed"

    @pytest.mark.parametrize("argv", [["mcp", "serve"], ["mcp", "serve", "--interactive"]])
    def test_no_mcp_server_starts_in_the_slot(self, argv: list[str], capfd: pytest.CaptureFixture[str]) -> None:
        status = t3_shim.main(argv)

        captured = capfd.readouterr()
        assert status == bridge_client.EX_USAGE
        assert "real t3" not in captured.out
        assert "mcp__teatree__" in captured.err

    def test_a_bridged_command_runs_in_the_worker_not_in_the_slot(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        with running_bridge() as bridge:
            monkeypatch.setenv(BRIDGE_DIR_SETTING, str(bridge.root))
            monkeypatch.setenv(bridge_client.RUN_TOKEN_SETTING, bridge.token())
            monkeypatch.chdir(bridge.cwd)

            status = t3_shim.main(["teatree", "tasks", "list"])

        output = capfd.readouterr().out
        assert status == 0
        assert '"argv": ["teatree", "tasks", "list"]' in output
        assert "real t3" not in output

    def test_t3_push_in_a_run_pod_with_no_control_database_publishes_its_ticket_in_the_worker_never_locally(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert shutil.which("t3", path=_run_pod_path()) == str(AGENT_BIN / "t3")
        for setting in REACH_SETTINGS:
            monkeypatch.delenv(setting, raising=False)
        with running_bridge() as bridge:
            monkeypatch.setenv(BRIDGE_DIR_SETTING, str(bridge.root))
            monkeypatch.setenv(bridge_client.RUN_TOKEN_SETTING, bridge.token(phase="debugging", ticket_refs=("42",)))
            monkeypatch.chdir(bridge.cwd)

            status = t3_shim.main(["push", "--branch", "factory/42-fix-x"])

        output = capfd.readouterr().out
        assert status == 0
        assert json.loads(output)["argv"] == ["teatree", "started_tickets", "publish", "42"]
        assert "real t3" not in output

    def test_an_admins_coordinator_approves_in_the_worker_which_holds_the_control_database(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        argv = ["teatree", "review", "approve", "org/repo", "2664"]
        with running_bridge() as bridge:
            monkeypatch.setenv(BRIDGE_DIR_SETTING, str(bridge.root))
            monkeypatch.setenv(bridge_client.RUN_TOKEN_SETTING, bridge.token(phase="coordinating"))
            monkeypatch.chdir(bridge.cwd)

            status = t3_shim.main(argv)

        output = capfd.readouterr().out
        assert status == 0
        assert json.dumps(argv) in output
        assert "real t3" not in output

    def test_run_tests_is_served_in_the_slot_and_never_by_the_images_t3(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.delenv(slot_tests.RUN_CONTEXT_SETTING, raising=False)

        status = t3_shim.main(["teatree", "run", "tests", "--", "tests/test_a.py"])

        captured = capfd.readouterr()
        assert status == bridge_client.EX_USAGE
        assert "t3 run tests" in captured.err
        assert "real t3" not in captured.out

    def test_every_other_run_command_still_runs_the_images_t3(self, capfd: pytest.CaptureFixture[str]) -> None:
        status = t3_shim.main(["teatree", "run", "lint"])

        assert status == 3
        assert capfd.readouterr().out.strip() == "real t3: teatree run lint"

    def test_run_tests_and_run_lint_in_an_nx_checkout_are_its_own_nx_and_never_the_images_t3(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
        (tmp_path / "node_modules" / ".bin" / "nx").write_text("", encoding="utf-8")
        (tmp_path / "nx.json").write_text("{}", encoding="utf-8")
        npx = tmp_path / "bin" / "npx"
        npx.parent.mkdir()
        npx.write_text('#!/bin/sh\necho "nx: $*"\nexit 6\n', encoding="utf-8")
        npx.chmod(0o755)
        monkeypatch.setenv("PATH", f"{npx.parent}:{os.environ['PATH']}")
        monkeypatch.chdir(tmp_path)

        statuses = [t3_shim.main(["teatree", "run", verb, "--", "web"]) for verb in ("tests", "lint")]

        assert statuses == [6, 6]
        assert capfd.readouterr().out.split("\n")[:2] == [
            "nx: --no-install nx test web",
            "nx: --no-install nx lint web",
        ]

    @pytest.mark.parametrize(
        ("argv", "said"),
        [
            (["teatree", "pr", "create", "7"], "use the mcp__teatree__pr_create tool"),
            (["teatree", "factory_secrets", "get", "x"], "reads the secret store"),
        ],
    )
    def test_a_command_that_is_neither_says_why_and_runs_nothing(
        self, argv: list[str], said: str, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status = t3_shim.main(argv)

        captured = capfd.readouterr()
        assert status == bridge_client.EX_USAGE
        assert said in captured.err
        assert "real t3" not in captured.out


class TestTheLaunchers:
    @pytest.mark.parametrize(
        ("script", "module"),
        [
            ("t3", "t3_shim"),
            ("hook-python", "bridge_client hook"),
            ("mcp-bridge", "bridge_client mcp"),
            ("claude-sandboxed", "client claude"),
        ],
    )
    def test_each_is_an_executable_that_hands_over_to_its_module(self, script: str, module: str) -> None:
        path = AGENT_BIN / script
        text = path.read_text(encoding="utf-8")

        assert path.stat().st_mode & 0o111
        assert text.startswith("#!/usr/bin/env bash")
        assert f"-P -m teatree.agent_sandbox.{module}" in text

    def test_the_hook_launcher_runs_the_interpreter_probe_locally_and_every_hook_through_the_bridge(self) -> None:
        text = (AGENT_BIN / "hook-python").read_text(encoding="utf-8")

        assert text.index('if [ "${1:-}" = -c ]') < text.index("bridge_client hook")
        assert 'exec /opt/factory/venv/bin/python "$@"' in text
