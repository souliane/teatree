"""``hooks/scripts/statusline_setup.sh`` — the one status-line installer — run for ``t3 setup`` and ``t3 doctor``."""

import shutil
from dataclasses import dataclass
from pathlib import Path

from teatree.utils.run import SUBPROCESS_UNREACHABLE, run_allowed_to_fail

SCRIPT = Path("hooks") / "scripts" / "statusline_setup.sh"
TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class StatuslineSetupResult:
    exit_code: int
    output: str


def run_statusline_setup(repo: Path, *args: str) -> StatuslineSetupResult | None:
    """The script's exit code and output, or ``None`` when it cannot run here (no bash, no script, a spawn failure)."""
    bash = shutil.which("bash")
    script = repo / SCRIPT
    if bash is None or not script.is_file():
        return None
    try:
        proc = run_allowed_to_fail([bash, str(script), *args], expected_codes=None, timeout=TIMEOUT_SECONDS, cwd=repo)
    except SUBPROCESS_UNREACHABLE:
        return None
    return StatuslineSetupResult(proc.returncode, proc.stdout.strip())
