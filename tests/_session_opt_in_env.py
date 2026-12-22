"""Run the suite's hook tests as sessions that opted in, as they were written to.

The plugin is inert in an attended session until ``/t3:interactive`` loads (``hooks/scripts/session_opt_in.py``).
Tests written against a live router keep it live: the patch covers this process, and a ``sitecustomize`` on
``PYTHONPATH`` applies the same patch in every hook interpreter a test spawns with an inherited environment.
A child given its own ``PYTHONPATH`` gets the ``sitecustomize`` directory prepended to it. A test that builds
its child environment from scratch without ``PYTHONPATH``, or carries ``@pytest.mark.real_session_opt_in``,
sees the real opt-in.
Every child that selects the core test overlay can import ``tests`` alone from the repo root, whatever its cwd.
"""

import atexit
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from hooks.scripts import session_opt_in

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
REAL_OPT_IN_MARKER = "real_session_opt_in"

CORE_TEST_OVERLAY = "tests._core_test_overlay:TeatreeOverlay"
# The core suite tests core with its own test overlay in place of the built-in default, in every interpreter it
# starts: this one through ``select_the_core_test_overlay``, a child through the ``sitecustomize`` below.
# The entered override is bound to a module-level name: a dropped one is closed at once, which undoes it.
_SELECT_THE_CORE_TEST_OVERLAY = f"""
try:
    from teatree.config.discovery import default_overlay_override as _override
except Exception:
    pass
else:
    import sys as _sys
    from importlib.machinery import PathFinder as _PathFinder

    class _CoreTestsFinder:
        @staticmethod
        def find_spec(name, path=None, target=None):
            return _PathFinder.find_spec(name, [{str(PLUGIN_ROOT)!r}]) if name == "tests" else None

    _sys.meta_path.append(_CoreTestsFinder)
    _CORE_TEST_OVERLAY_SELECTION = _override({CORE_TEST_OVERLAY!r})
    _CORE_TEST_OVERLAY_SELECTION.__enter__()
"""
# The namespace the snippet runs in here: it lives as long as this module, so the selection holds for the session.
_SESSION_SELECTION: dict[str, object] = {}

_SITECUSTOMIZE = (
    """import sys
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
    + _SELECT_THE_CORE_TEST_OVERLAY
)


def select_the_core_test_overlay() -> None:
    exec(_SELECT_THE_CORE_TEST_OVERLAY, _SESSION_SELECTION)  # noqa: S102 — the one snippet a child interpreter also runs, defined once above
    site = Path(tempfile.mkdtemp(prefix="core-test-overlay-site-"))
    atexit.register(shutil.rmtree, site, ignore_errors=True)
    (site / "sitecustomize.py").write_text(_SELECT_THE_CORE_TEST_OVERLAY, encoding="utf-8")
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(site), os.environ.get("PYTHONPATH", "")]))


def write_sitecustomize(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sitecustomize.py").write_text(_SITECUSTOMIZE.format(root=str(PLUGIN_ROOT)), encoding="utf-8")
    return directory


def treat_every_session_as_opted_in(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, sitecustomize_dir: Path
) -> None:
    if request.node.get_closest_marker(REAL_OPT_IN_MARKER):
        return
    monkeypatch.setattr(session_opt_in, "opted_in", lambda _session_id: True)
    inherited = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(part for part in (str(sitecustomize_dir), inherited) if part))
    _keep_sitecustomize_on_explicit_pythonpath(monkeypatch, str(sitecustomize_dir))


def _keep_sitecustomize_on_explicit_pythonpath(monkeypatch: pytest.MonkeyPatch, sitecustomize_dir: str) -> None:
    """A child given its own ``PYTHONPATH`` (the hook-router subprocess tests) still loads the opt-in patch."""
    original = subprocess.Popen.__init__

    def init(self: subprocess.Popen, *args: object, env: dict[str, str] | None = None, **kwargs: object) -> None:
        if env is not None and "PYTHONPATH" in env:
            parts = [part for part in env["PYTHONPATH"].split(os.pathsep) if part]
            if sitecustomize_dir not in parts:
                env = {**env, "PYTHONPATH": os.pathsep.join([*parts, sitecustomize_dir])}
        original(self, *args, env=env, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
