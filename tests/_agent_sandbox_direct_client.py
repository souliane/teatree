"""What the worker's client does over a runner's socket, without a cluster in between: for tests of the runner alone."""

import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from unittest.mock import patch

from teatree.agent_sandbox.client import EX_TEMPFAIL, EX_USAGE, run_terms, start_directory
from teatree.agent_sandbox.env_scope import scoped_env
from teatree.agent_sandbox.placement import (
    RunLostError,
    RunRefusedError,
    exit_status_of,
    greeted,
    hand_over,
    request_of,
)

SOCKET_SETTING = "DIRECT_CLIENT_SOCKET"


def scoped_without_identity(source: Mapping[str, str]) -> dict[str, str]:
    """The launcher's scoped env minus the commit identity, which is a database read and a runner test has no database."""
    with patch("teatree.agent_sandbox.env_scope.identity_env", return_value={}):
        return scoped_env(source)


def main(args: Sequence[str]) -> int:
    answered = greeted(Path(os.environ[SOCKET_SETTING]))
    if answered is None:
        sys.stderr.write("no runner is listening\n")
        return EX_TEMPFAIL
    conn, nonce = answered
    cwd = start_directory(os.environ)
    with conn:
        try:
            terms = run_terms()
            request = request_of(args[0], args[1:], scoped_without_identity(os.environ), cwd)
            hand_over(conn, nonce, Path(os.environ["FACTORY_AGENT_TRUST_PRIVATE_KEY"]), request, terms)
            return exit_status_of(conn, None)
        except RunRefusedError as exc:
            sys.stderr.write(f"the sandbox refused the run: {exc}\n")
            return EX_USAGE
        except (OSError, RunLostError) as exc:
            sys.stderr.write(f"{exc}\n")
            return EX_TEMPFAIL


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
