import os
import threading
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeAgentOptions

from teatree.agent_sandbox import bridge as bridge_module
from teatree.agent_sandbox import dispatch
from teatree.agent_sandbox.bridge import BRIDGE_DIR_SETTING, BridgeConfig, BridgeServer
from teatree.agent_sandbox.env_scope import scoped_env
from teatree.agent_sandbox.grants import GrantBook
from tests._control_plane import enter_control_plane

SHA_N = "1" * 40
SHA_NEXT = "2" * 40


def test_worker_generations_select_separate_bridge_sockets_and_grant_books(tmp_path: Path) -> None:
    old = BridgeConfig.from_env({BRIDGE_DIR_SETTING: str(tmp_path), "FACTORY_GENERATION": SHA_N})
    new = BridgeConfig.from_env({BRIDGE_DIR_SETTING: str(tmp_path), "FACTORY_GENERATION": SHA_NEXT})

    assert old.directory == tmp_path / "g" / SHA_N
    assert new.directory == tmp_path / "g" / SHA_NEXT
    assert old.socket_path != new.socket_path
    assert old.grants.directory != new.grants.directory


def test_a_run_carries_its_generations_bridge_directory_through_the_slot_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enter_control_plane(monkeypatch)
    monkeypatch.setenv(BRIDGE_DIR_SETTING, str(tmp_path))
    monkeypatch.setenv("FACTORY_GENERATION", SHA_NEXT)
    config = BridgeConfig.from_env(os.environ)
    token = config.grants.mint(task_id=7, mcp_flags=(), lifetime_seconds=60)
    with dispatch.RunScope(token, tmp_path / "context.json").entered():
        options = dispatch.sandboxed_options(ClaudeAgentOptions())
        child = scoped_env(options.env)

    assert child[BRIDGE_DIR_SETTING] == str(tmp_path / "g" / SHA_NEXT)
    assert config.grants.lookup(child["FACTORY_AGENT_RUN_TOKEN"]).task_id == 7


class SocketBoundary:
    def __init__(self, *_: object) -> None:
        self._closed = threading.Event()

    def bind(self, path: str) -> None:
        Path(path).touch()

    def listen(self, _backlog: int) -> None:
        pass

    def settimeout(self, _seconds: float) -> None:
        pass

    def accept(self) -> tuple[object, object]:
        self._closed.wait(0.01)
        raise TimeoutError

    def close(self) -> None:
        self._closed.set()


def test_retiring_a_bridge_keeps_a_successors_socket_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module.socket, "socket", SocketBoundary)
    config = BridgeConfig.from_env({BRIDGE_DIR_SETTING: str(tmp_path)})
    server = BridgeServer(config, GrantBook(tmp_path / "grants"))
    replacement = tmp_path / "successor-socket"
    replacement.write_text("new worker owns this path", encoding="utf-8")
    replacement.replace(config.socket_path)

    server.stop()

    assert config.socket_path.read_text(encoding="utf-8") == "new worker owns this path"
