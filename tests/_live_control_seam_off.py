"""Pytest plugin: with T3_SEAM_OFF=<dotted seam>:<kind> the named seam is disabled for the whole run."""

import importlib
import os

import pytest

SEAM_OFF_ENV = "T3_SEAM_OFF"
DISABLES: dict[str, object] = {"returns_none": lambda *_args, **_kwargs: None, "empty": ()}


def resolve_seam(seam: str) -> tuple[object, str]:
    parts = seam.split(".")
    for split in range(len(parts) - 1, 0, -1):
        try:
            owner: object = importlib.import_module(".".join(parts[:split]))
        except ModuleNotFoundError:
            continue
        for name in parts[split:-1]:
            owner = getattr(owner, name)
        return owner, parts[-1]
    msg = f"no importable module in {seam}"
    raise LookupError(msg)


def pytest_sessionstart(session: pytest.Session) -> None:
    spec = os.environ.get(SEAM_OFF_ENV, "")
    if not spec:
        return
    seam, _, kind = spec.rpartition(":")
    owner, name = resolve_seam(seam)
    patch = pytest.MonkeyPatch()
    patch.setattr(owner, name, DISABLES[kind])
    session.config.add_cleanup(patch.undo)
