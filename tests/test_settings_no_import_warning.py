"""Importing teatree settings must not emit a warning (filterwarnings=error).

An operational nudge belongs in ``t3 doctor check``, not in a Python warning at settings
import. The suite imports settings on every collection under ``filterwarnings = ["error"]``,
so a settings-level warning is a hard collection error that forces ``SKIP=pytest`` /
``--no-verify``. This pins that the import path stays warning-free.
"""

import importlib.resources
import os
import subprocess
import sys


def test_settings_import_emits_no_warning(tmp_path) -> None:
    """``import teatree.settings`` in a fresh subprocess under ``-W error`` must succeed.

    A subprocess keeps the in-process ``sys.modules`` (and the shared ``DATABASES`` objects
    other tests assert identity against) from being reloaded or swapped. It points DATA_DIR
    at a sandbox via ``XDG_DATA_HOME`` so the import never touches the real data dir.
    """
    env = dict(os.environ)
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg")
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", "import teatree.settings"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"importing teatree.settings emitted a warning (or failed) under -W error:\n{proc.stderr}"
    )


def test_settings_module_does_not_call_warnings_warn() -> None:
    source = importlib.resources.files("teatree").joinpath("settings.py").read_text()
    assert "warnings.warn" not in source, (
        "teatree/settings.py must not warn at import -- operational notices live "
        "in `t3 doctor check`, or filterwarnings=error breaks pytest collection"
    )
