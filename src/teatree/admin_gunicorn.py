"""The admin's gunicorn settings: ``t3 admin`` and the image's admin role both load them with ``--config``.

One threaded worker, not N processes: the single-operator admin is I/O-light, and a second full-Django process
risks the container's memory limit; threads give concurrency within one process's footprint.
"""

import sys
from collections.abc import Sequence

DEFAULT_PORT = 8000
CONFIG = f"python:{__name__}"
EX_BAD_CALL = 2

#: Loopback unless a launcher names a wider bind: ``t3 admin`` passes its --host, the image's admin role its pod's.
bind = f"127.0.0.1:{DEFAULT_PORT}"
workers = 1
threads = 4
timeout = 120


def main(argv: Sequence[str] | None = None) -> int:
    match list(sys.argv[1:] if argv is None else argv):
        case ["port"]:
            sys.stdout.write(f"{DEFAULT_PORT}\n")
            return 0
        case _:
            sys.stderr.write("usage: python -m teatree.admin_gunicorn port\n")
            return EX_BAD_CALL


if __name__ == "__main__":
    raise SystemExit(main())
