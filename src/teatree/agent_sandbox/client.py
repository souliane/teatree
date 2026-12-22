"""The worker's side: place a run in its pod, pass its own streams through, exit with the child's status."""

import os
import shutil
import subprocess  # noqa: S404 — a version probe runs the image's own binary, never a run's
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from teatree.agent_sandbox.env_scope import scoped_env
from teatree.agent_sandbox.job_placement import JobPlacement
from teatree.agent_sandbox.placement import NoIdleSlotError, RunLostError, RunRefusedError, RunTerms
from teatree.agent_sandbox.runner import CWD_ROOT_SETTING, DEFAULT_CWD_ROOT
from teatree.core.push.factory_commit_identity import FactoryCommitIdentityError

WAIT_SETTING = "FACTORY_AGENT_RUN_WAIT_SECONDS"
DEFAULT_WAIT_SECONDS = 120.0
EX_USAGE = 64
EX_TEMPFAIL = 75
LOCAL_PROBES = (["-v"], ["--version"], ["-h"], ["--help"])


def start_directory(env: Mapping[str, str]) -> Path:
    cwd = Path.cwd().resolve()
    root = Path(env.get(CWD_ROOT_SETTING, DEFAULT_CWD_ROOT)).resolve()
    return cwd if cwd.is_relative_to(root) else root


def run_terms() -> RunTerms:
    return RunTerms(
        wait_seconds=float(os.environ.get(WAIT_SETTING, DEFAULT_WAIT_SECONDS)),
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        sys.stderr.write("usage: client <target> [argument ...]\n")
        return EX_USAGE
    if args[1:] in LOCAL_PROBES and (binary := shutil.which(args[0])):
        return subprocess.run([binary, *args[1:]], check=False).returncode  # noqa: S603 — no shell; a probe of the image's own binary
    cwd = start_directory(os.environ)
    try:
        return JobPlacement.from_env(os.environ).run(
            args[0],
            args[1:],
            env=scoped_env(os.environ),
            cwd=cwd,
            terms=run_terms(),
        )
    except (NoIdleSlotError, RunLostError) as exc:
        sys.stderr.write(f"{exc}\n")
        return EX_TEMPFAIL
    except (RunRefusedError, FactoryCommitIdentityError) as exc:
        sys.stderr.write(f"the sandbox refused the run: {exc}\n")
        return EX_USAGE


if __name__ == "__main__":
    sys.exit(main())
