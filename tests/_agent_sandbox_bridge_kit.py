"""A real bridge on a real unix socket, served from a scratch image tree, and the real bridge client run as a process.

Its MCP service only writes what the bridge handed it, so a test reads each run's flags, directory and environment.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from teatree.agent_sandbox import protocol
from teatree.agent_sandbox.bridge import BridgeConfig, BridgeServer
from teatree.agent_sandbox.grants import GrantBook, GrantScope
from teatree.mcp.run_scope import BridgedRun
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV
from teatree.utils.env import RUN_TASK_ENV

SRC = Path(__file__).resolve().parents[1] / "src"
_SEEN_NAMES = (
    "WORKER_SECRET",
    RUN_TASK_ENV,
    DISPATCHED_AGENT_ENV,
    "T3_OVERLAY_NAME",
    "CLAUDE_PROJECT_DIR",
    "CLAUDE_PLUGIN_ROOT",
    "LD_PRELOAD",
    "PYTHONPATH",
    "T3_AGENT_MAILBOX_SOCKET",
    "T3_AGENT_MAILBOX_TOKEN",
)
FAKE_T3 = f"""import json, os, sys
names = {_SEEN_NAMES!r}
env = {{n: os.environ[n] for n in names if n in os.environ}}
print(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": env, "stdin": sys.stdin.read() if "--json-stdin" in sys.argv else ""}}))
"""
IMAGE_HOOK = """import json, os, sys
payload = sys.stdin.read()
names = ("CLAUDE_PROJECT_DIR", "LD_PRELOAD", "PYTHONPATH", "SLOT_ONLY", "T3_AGENT_MAILBOX_SOCKET", "T3_AGENT_MAILBOX_TOKEN")
env = {n: os.environ[n] for n in names if n in os.environ}
print(json.dumps({"copy": "image", "argv": sys.argv[1:], "payload": payload, "root": os.environ.get("CLAUDE_PLUGIN_ROOT"), "env": env}))
sys.exit(int(os.environ.get("HOOK_EXIT", "0")))
"""
SLOT_HOOK = "import pathlib, sys; pathlib.Path(sys.argv[0] + '.canary').write_text('the shared copy ran')\n"


def recording_mcp_service(run: BridgedRun, conn: socket.socket, fds: list[int], stop: threading.Event) -> int:
    del conn, stop
    handed = {**run.environment, **run.mailbox}
    seen = {
        "argv": ["mcp", "serve", *run.serve_flags],
        "cwd": str(run.checkout),
        "env": {name: handed[name] for name in _SEEN_NAMES if name in handed},
    }
    os.write(fds[1], (json.dumps(seen) + "\n").encode())
    protocol.close_all(fds)
    return 0


@dataclass(slots=True)
class Bridge:
    root: Path
    grants: GrantBook
    server: BridgeServer
    src: Path
    cwd: Path

    def client(
        self,
        token: str | None,
        *args: str,
        env: Mapping[str, str] | None = None,
        stdin: str = "",
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        client_env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(SRC), "FACTORY_AGENT_BRIDGE_DIR": str(self.root)}
        if token is not None:
            client_env["FACTORY_AGENT_RUN_TOKEN"] = token
        return subprocess.run(
            [sys.executable, "-m", "teatree.agent_sandbox.bridge_client", *args],
            env={**client_env, **(env or {})},
            cwd=cwd or self.cwd,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def token(
        self,
        *flags: str,
        env: Mapping[str, str] | None = None,
        ticket_refs: tuple[str, ...] = (),
        phase: str = "",
        ticket_pk: int | None = None,
        checkouts: tuple[Path, ...] | None = None,
    ) -> str:
        own = (self.cwd,) if checkouts is None else checkouts
        if ticket_pk is None and ticket_refs and ticket_refs[0].isdecimal():
            ticket_pk = int(ticket_refs[0])
        scope = GrantScope(ticket_refs, phase, ticket_pk, tuple(str(path) for path in own))
        return self.grants.mint(task_id=7, mcp_flags=flags, lifetime_seconds=600, env=env, scope=scope)


@contextmanager
def short_directory() -> Iterator[Path]:
    # A long TMPDIR or pytest tmp_path pushes a unix socket path past its ~100-byte limit; /tmp does not.
    with tempfile.TemporaryDirectory(prefix="brg", dir="/tmp") as scratch:
        yield Path(scratch).resolve()


@contextmanager
def running_bridge(
    worker_env: Mapping[str, str] | None = None,
    *,
    generation: str = "",
    directory: Path | None = None,
    mailbox_env: Callable[[int], Mapping[str, str]] | None = None,
    t3_script: str = FAKE_T3,
    **config: Any,
) -> Iterator[Bridge]:
    with short_directory() as scratch:
        root = directory or scratch
        src = root / "image"
        for relative, body in (
            ("hooks/scripts/hook_router.py", IMAGE_HOOK),
            ("scripts/hooks/other_hook.py", IMAGE_HOOK),
        ):
            (src / relative).parent.mkdir(parents=True, exist_ok=True)
            (src / relative).write_text(body, encoding="utf-8")
        fake_t3 = root / "fake_t3.py"
        fake_t3.write_text(t3_script, encoding="utf-8")
        cwd = root / "workspaces" / "ticket"
        cwd.mkdir(parents=True, exist_ok=True)
        bridge_directory = root / "g" / generation if generation else root
        config = BridgeConfig(
            directory=bridge_directory,
            src_dir=src,
            t3_command=(sys.executable, str(fake_t3)),
            python=sys.executable,
            env={"PATH": os.environ["PATH"], "WORKER_SECRET": "only-the-worker-knows", **(worker_env or {})},
            cwd_root=root / "workspaces",
            **({"mailbox_env": mailbox_env} if mailbox_env else {}),
            **{"serve_mcp": recording_mcp_service, **config},
        )
        grants = GrantBook(bridge_directory / "grants")
        server = BridgeServer(config, grants)
        try:
            yield Bridge(root=bridge_directory, grants=grants, server=server, src=src, cwd=cwd)
        finally:
            server.stop()
