"""What a run's user left in its temp roots, removed once the slot's one run ends."""

import shutil
import subprocess  # noqa: S404 — removing a finished run's temp files as the run's own user
from pathlib import Path

from teatree.agent_sandbox.identity import ChildIdentity

REMOVE_TIMEOUT_SECONDS = 120


def remove_run_temp(roots: tuple[Path, ...], identity: ChildIdentity) -> None:
    """Remove what the run's user left in its temp roots: a slot serves one run, so all of it is that run's."""
    left = [entry for root in roots if root.is_dir() for entry in root.iterdir() if owned_by(entry, identity.uid)]
    if not left:
        return
    # The runner holds no DAC override, so the run's own files are removed as the run's own user.
    rm = shutil.which("rm") or "/bin/rm"
    subprocess.run(  # noqa: S603 — a fixed argv of paths this runner listed
        [rm, "-rf", "--", *map(str, left)],
        check=False,
        timeout=REMOVE_TIMEOUT_SECONDS,
        capture_output=True,
        **identity.popen_arguments(),
    )


def owned_by(entry: Path, uid: int) -> bool:
    try:
        return entry.lstat().st_uid == uid
    except OSError:
        return False
