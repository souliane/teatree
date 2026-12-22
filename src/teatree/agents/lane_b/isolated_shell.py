"""Where a run's shell commands execute when the process that drives the run must not be the one that runs them."""

from collections.abc import Mapping
from pathlib import Path
from typing import Protocol


class IsolatedShell(Protocol):
    async def run(self, command: str, *, cwd: Path, env: Mapping[str, str], seconds: float) -> tuple[int, str]:
        """The command's exit status and combined output; ``TimeoutError`` when it ran past *seconds*."""
        ...
