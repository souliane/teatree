"""A readable PID namespace for tests that record this process's execution context on any host."""

from pathlib import Path

import pytest

from teatree.utils import host_os


def pin_pid_namespace(proc_root: Path, monkeypatch: pytest.MonkeyPatch, *, namespace: str) -> None:
    link = proc_root / "self/ns/pid"
    link.parent.mkdir(parents=True)
    link.symlink_to(namespace)
    monkeypatch.setattr(host_os, "PROC_ROOT", proc_root)
