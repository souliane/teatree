"""The `t3` an agent slot runs: it serves each command by the route the table gives it."""

import os
import signal
import subprocess  # noqa: S404 — the local route starts the image's own t3, which is this module's whole job
import sys
from collections.abc import Sequence
from types import FrameType
from typing import NoReturn

from teatree.agent_sandbox import bridge_client, slot_tests
from teatree.agent_sandbox.real_t3 import real_t3
from teatree.agent_sandbox.t3_routes import Via, classify
from teatree.utils.exit_status import exit_status

TERMINATED_EXIT_STATUS = exit_status(-signal.SIGTERM)


def _exit_when_terminated(_signal: int, _frame: FrameType | None) -> NoReturn:
    raise SystemExit(TERMINATED_EXIT_STATUS)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    route = classify(args)
    if route.via is Via.LOCAL:
        if (task := slot_tests.nx_task(args)) is not None and (status := slot_tests.run_nx(*task)) is not None:
            return status
        if (pytest_args := slot_tests.pytest_arguments(args)) is not None:
            previous = signal.signal(signal.SIGTERM, _exit_when_terminated)
            try:
                return slot_tests.run(pytest_args)
            finally:
                signal.signal(signal.SIGTERM, previous)
        return subprocess.run([real_t3(os.environ), *args], check=False).returncode  # noqa: S603 — no shell; the image's own t3
    if route.via is Via.BRIDGED:
        return bridge_client.call("t3", args)
    reason = route.hint or "it is not served from an agent slot"
    sys.stderr.write(f"t3 {' '.join(args)}: {route.via} - {reason}\n")
    return bridge_client.EX_USAGE


if __name__ == "__main__":
    sys.exit(main())
