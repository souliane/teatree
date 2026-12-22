"""The slot's bridge command says what is wrong in words and exits with the status its caller can act on."""

import json
import subprocess
from pathlib import Path

import pytest

from teatree.agent_sandbox import bridge_client
from teatree.agent_sandbox.bridge import BRIDGE_DIR_SETTING, CWD_ROOT_SETTING
from teatree.core.invocation_cwd import INVOCATION_CWD_ENV, ORIG_CWD_ENV
from tests._agent_sandbox_bridge_kit import Bridge, running_bridge


def _arrange(monkeypatch: pytest.MonkeyPatch, directory: Path, token: str | None, cwd: Path) -> None:
    monkeypatch.setenv(BRIDGE_DIR_SETTING, str(directory))
    if token is None:
        monkeypatch.delenv(bridge_client.RUN_TOKEN_SETTING, raising=False)
    else:
        monkeypatch.setenv(bridge_client.RUN_TOKEN_SETTING, token)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PWD", str(cwd))
    for launcher_variable in (INVOCATION_CWD_ENV, ORIG_CWD_ENV):
        monkeypatch.delenv(launcher_variable, raising=False)


class TestTheCommand:
    @pytest.mark.parametrize("argv", [[], ["shell", "id"]])
    def test_with_no_kind_or_an_unknown_one_it_says_how_it_is_used(
        self, argv: list[str], capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert bridge_client.main(argv) == bridge_client.EX_USAGE
        assert "usage" in capfd.readouterr().err

    def test_without_a_run_token_it_says_the_run_was_given_no_grant(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        _arrange(monkeypatch, tmp_path, None, tmp_path)

        assert bridge_client.main(["mcp"]) == bridge_client.EX_USAGE
        assert "no bridge grant" in capfd.readouterr().err

    def test_with_no_bridge_listening_it_says_the_worker_is_unreachable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        _arrange(monkeypatch, tmp_path, "a-token", tmp_path)

        assert bridge_client.main(["mcp"]) == bridge_client.EX_UNAVAILABLE
        assert "not reachable" in capfd.readouterr().err

    def test_a_refusal_is_reported_with_the_reason_and_is_a_usage_error(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        with running_bridge() as bridge:
            _arrange(monkeypatch, bridge.root, "never-minted", bridge.cwd)

            status = bridge_client.main(["mcp"])

        assert status == bridge_client.EX_USAGE
        assert "unknown, revoked or expired" in capfd.readouterr().err

    def test_a_served_run_leaves_its_output_on_the_streams_and_returns_its_status(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        with running_bridge() as bridge:
            _arrange(monkeypatch, bridge.root, bridge.token("--read-only"), bridge.cwd)

            status = bridge_client.main(["mcp"])

        assert status == 0
        assert '"argv": ["mcp", "serve", "--read-only"]' in capfd.readouterr().out


class TestTheWorkingDirectoryItNames:
    @staticmethod
    def _from_outside_the_workspaces(bridge: Bridge, **caller: str) -> subprocess.CompletedProcess[str]:
        root = {CWD_ROOT_SETTING: str(bridge.cwd.parent)}
        return bridge.client(bridge.token(), "mcp", env={**root, **caller}, cwd=bridge.src)

    def test_a_process_started_outside_the_workspaces_names_the_directory_its_caller_stood_in(self) -> None:
        with running_bridge() as bridge:
            result = self._from_outside_the_workspaces(bridge, T3_ORIG_CWD=str(bridge.cwd))

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["cwd"] == str(bridge.cwd.resolve())

    def test_with_no_caller_directory_the_bridge_still_refuses_the_process_directory(self) -> None:
        with running_bridge() as bridge:
            result = self._from_outside_the_workspaces(bridge)

        assert result.returncode == bridge_client.EX_USAGE
        assert "is not under" in result.stderr

    def test_a_caller_directory_outside_the_workspaces_is_refused_as_before(self) -> None:
        with running_bridge() as bridge:
            result = self._from_outside_the_workspaces(bridge, T3_ORIG_CWD=str(bridge.src))

        assert result.returncode == bridge_client.EX_USAGE
        assert "is not under" in result.stderr
