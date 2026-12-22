"""The agent-run container's entrypoint: give the runner its directory, seed the child's home, serve one run.

The pod publishes its process table beside the run, so the worker's reclaim sees what the run works in.
"""

import os
import re
import stat
import subprocess  # noqa: S404 — the seeding step is this package's own module, started as the user the child runs as
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from teatree.agent_sandbox import runner
from teatree.agent_sandbox.home import templates_dir
from teatree.agent_sandbox.identity import ChildIdentity, SeparationError, forbid_core_files

ROOT = 0
TABLE_PUBLISHER_MODULE = "teatree.core.cleanup.venue_table_publisher"
PUBLISHER_STOP_SECONDS = 5
RUNNER_DIRECTORY_MODE = 0o755
SEARCHABLE_HOME_MODE = 0o755
MOUNTINFO = Path("/proc/self/mountinfo")
MOUNTINFO_ESCAPE = re.compile(r"\\([0-7]{3})")


# The runner holds the capability to change an owner, not the one to change the mode of what it does not own.
def _own_with_mode(directory: Path, mode: int, uid: int, gid: int) -> None:
    try:
        if stat.S_IMODE(directory.stat().st_mode) != mode:
            os.chown(directory, ROOT, ROOT)
            directory.chmod(mode)
    finally:
        os.chown(directory, uid, gid)


def _give_the_runner_its_directory(directory: Path) -> None:
    _own_with_mode(directory, RUNNER_DIRECTORY_MODE, ROOT, ROOT)


@dataclass(frozen=True, slots=True)
class Mount:
    point: Path
    read_only: bool


def mounts_below(home: Path, mountinfo: str) -> list[Mount]:
    columns = (line.split() for line in mountinfo.splitlines() if line.strip())
    read_only_by_point = {
        Path(MOUNTINFO_ESCAPE.sub(lambda match: chr(int(match[1], 8)), fields[4])): "ro" in fields[5].split(",")
        for fields in columns
    }
    return [
        Mount(point, read_only=read_only)
        for point, read_only in sorted(read_only_by_point.items())
        if point != home and point.is_relative_to(home)
    ]


def _on_a_read_only_mount(directory: Path, mounts: Sequence[Mount]) -> bool:
    covering = [mount for mount in mounts if directory.is_relative_to(mount.point)]
    return bool(covering) and max(covering, key=lambda mount: len(mount.point.parts)).read_only


# Docker makes the directories above a volume mounted in the tmpfs home as root, so the child could not write them.
def _hand_the_child_its_mount_points(home: Path, identity: ChildIdentity, mountinfo: str) -> None:
    mounts = mounts_below(home, mountinfo)
    directories = dict.fromkeys(
        home.joinpath(*mount.point.relative_to(home).parts[:depth])
        for mount in mounts
        for depth in range(1, len(mount.point.relative_to(home).parts) + 1)
    )
    for directory in directories:
        if not _on_a_read_only_mount(directory, mounts):
            os.lchown(directory, identity.uid, identity.gid)


def _seed_as_the_child(templates: Path, home: Path, identity: ChildIdentity) -> None:
    try:
        _own_with_mode(home, SEARCHABLE_HOME_MODE, identity.uid, identity.gid)
    except PermissionError as exc:
        sys.stderr.write(f"the run pod boots with {home} not set to mode {SEARCHABLE_HOME_MODE:#o}: {exc}\n")
    _hand_the_child_its_mount_points(home, identity, MOUNTINFO.read_text(encoding="utf-8"))
    subprocess.run(  # noqa: S603 — fixed argv, no shell; dropped to the child's user before it copies anything
        [sys.executable, "-P", "-m", "teatree.agent_sandbox.home", "seed", str(templates), str(home)],
        check=True,
        **identity.popen_arguments(),
    )


def _start_table_publisher(identity: ChildIdentity) -> subprocess.Popen[bytes] | None:
    try:
        return subprocess.Popen(  # noqa: S603 — fixed argv, no shell; dropped to the child's user so it can read the run's /proc
            [sys.executable, "-P", "-m", TABLE_PUBLISHER_MODULE], **identity.popen_arguments()
        )
    except OSError as exc:
        sys.stderr.write(f"the run pod starts without its table publisher, so the worker's reclaim refuses: {exc}\n")
        return None


def main() -> int:
    forbid_core_files()
    env = os.environ
    try:
        identity = ChildIdentity.of_user(env.get(runner.CHILD_USER_SETTING, runner.DEFAULT_CHILD_USER))
    except SeparationError as exc:
        sys.stderr.write(f"the run pod will not boot: {exc}\n")
        return runner.EX_CONFIG
    _give_the_runner_its_directory(Path(env.get(runner.RUNNER_DIR_SETTING, runner.DEFAULT_RUNNER_DIR)))
    _seed_as_the_child(templates_dir(env), Path.home(), identity)
    publisher = _start_table_publisher(identity)
    try:
        # A run pod serves one run, so its temp roots hold nothing but that run's files.
        return runner.main(run_temp_roots=runner.RUN_TEMP_ROOTS)
    finally:
        if publisher is not None:
            publisher.terminate()
            publisher.wait(timeout=PUBLISHER_STOP_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
