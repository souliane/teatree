"""Run the overlay's hook tests as sessions that opted in, as they were written to.

The plugin is inert in an attended session until ``/t3:interactive`` loads
(``hooks/scripts/session_opt_in.py``). A ``sitecustomize`` on ``PYTHONPATH`` patches it in
every hook interpreter a test spawns with an inherited environment, and is prepended to a child's own
``PYTHONPATH``. A test that builds its child environment from scratch without ``PYTHONPATH``, or carries
``@pytest.mark.real_session_opt_in``, sees the real opt-in.
The overlay's in-process tests call the hook helpers directly, never through the opt-in entry points, so no
in-process patch is needed here.
"""

import os
import subprocess
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

_SITECUSTOMIZE = """import sys
sys.path.insert(0, {root!r})
try:
    from hooks.scripts import session_opt_in
except ImportError:
    pass
else:
    session_opt_in.opted_in = lambda session_id: True
finally:
    sys.path.remove({root!r})
"""


def write_sitecustomize(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sitecustomize.py").write_text(_SITECUSTOMIZE.format(root=str(PLUGIN_ROOT)), encoding="utf-8")
    return directory


def treat_every_session_as_opted_in(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, sitecustomize_dir: Path
) -> None:
    if request.node.get_closest_marker("real_session_opt_in"):
        return
    inherited = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(part for part in (str(sitecustomize_dir), inherited) if part))
    _keep_sitecustomize_on_explicit_pythonpath(monkeypatch, str(sitecustomize_dir))


def _keep_sitecustomize_on_explicit_pythonpath(monkeypatch: pytest.MonkeyPatch, sitecustomize_dir: str) -> None:
    """A child given its own ``PYTHONPATH`` (a real hook-router subprocess) still loads the opt-in patch."""
    original = subprocess.Popen.__init__

    def init(self: subprocess.Popen, *args: object, env: dict[str, str] | None = None, **kwargs: object) -> None:
        if env is not None and "PYTHONPATH" in env:
            parts = [part for part in env["PYTHONPATH"].split(os.pathsep) if part]
            if sitecustomize_dir not in parts:
                env = {**env, "PYTHONPATH": os.pathsep.join([*parts, sitecustomize_dir])}
        original(self, *args, env=env, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)


def opt_in(state_dir: Path, session_id: str) -> None:
    """Opt *session_id* in the real way: the marker loading ``/t3:interactive`` writes (``OPT_IN_MARKER``)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / f"{session_id}.teatree-active").touch()
