"""Every ticket an existing test creates may start; a test of the start gate itself carries ``real_start_gate``."""

import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.utils.env import RUN_TASK_ENV

MARKER = "real_start_gate"
CLEAN = b"HOME=/w\0"
OURS = os.getuid()
ROOT = 0


@contextmanager
def start_gate_lifted_unless_real(request: pytest.FixtureRequest) -> Iterator[None]:
    if MARKER in request.keywords:
        yield
        return
    with patch("teatree.core.models.ticket_start_record._held", return_value=None):
        yield


@dataclass(frozen=True, slots=True)
class Hop:
    """One process from the terminal upward: its owner, its start environment (``None``: unreadable), its status."""

    environ: bytes | None = CLEAN
    uid: int = OURS
    status: bool = True


#: An admin's shell under a root-owned login service, at the top of its pid namespace (``kubectl exec`` has the same).
ADMIN_SHELL = (Hop(), Hop(environ=None, uid=ROOT))


def process_chain(root: Path, hops: tuple[Hop, ...], *, init: bool = False) -> None:
    """*hops* from this process upward under *root*; above the last, pid 1 owned by root when *init*, else the edge."""
    pids = [os.getpid(), *range(9001, 9000 + len(hops))]
    if init:
        hops, pids = (*hops, Hop(environ=None, uid=ROOT)), [*pids, 1]
    for pid, parent, hop in zip(pids, [*pids[1:], 0], hops, strict=True):
        (root / str(pid)).mkdir(parents=True, exist_ok=True)
        if hop.status:
            uid = "\t".join([str(hop.uid)] * 4)
            (root / str(pid) / "status").write_text(f"Name:\tx\nUid:\t{uid}\nPPid:\t{parent}\n", encoding="utf-8")
        if hop.environ is not None:
            (root / str(pid) / "environ").write_bytes(hop.environ)


@contextmanager
def at_a_terminal(login: str, *, chain: tuple[Hop, ...] = ADMIN_SHELL, init: bool = False) -> Iterator[None]:
    """A terminal of *login* whose processes upward are *chain* (an admin's shell under a root service by default)."""
    env = {key: value for key, value in os.environ.items() if key != RUN_TASK_ENV} | {"LOGNAME": login, "USER": login}
    with (
        tempfile.TemporaryDirectory() as proc,
        patch("teatree.core.intake.interactive_operator.PROC_ROOT", Path(proc)),
        patch.dict(os.environ, env, clear=True),
        patch.object(sys.stdin, "isatty", return_value=True),
        patch.object(sys.stdout, "isatty", return_value=True),
        patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name=login)),
    ):
        process_chain(Path(proc), chain, init=init)
        yield
