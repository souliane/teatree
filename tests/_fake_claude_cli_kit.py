"""A scripted ``claude`` child that the real SDK and ``ClaudeSdkHarness`` drive: written to disk, found on PATH, reached through the harness."""

import os
import stat
import sys
from collections.abc import Iterator
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from claude_agent_sdk import ClaudeAgentOptions

from teatree.agents.harness import ClaudeSdkHarness, HarnessSession


@contextmanager
def installed_fake_claude_cli(directory: Path, source: str) -> Iterator[Path]:
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "claude"
    cli.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1"}
    with patch.dict(os.environ, env):
        os.environ.pop("ANTHROPIC_BASE_URL", None)
        yield cli


@contextmanager
def harness_spawning(cli: Path) -> Iterator[None]:
    real_open = ClaudeSdkHarness.open

    def open_on_fake_cli(options: ClaudeAgentOptions) -> AbstractAsyncContextManager[HarnessSession]:
        return real_open(replace(options, cli_path=cli))

    with patch.object(ClaudeSdkHarness, "open", staticmethod(open_on_fake_cli)):
        yield
