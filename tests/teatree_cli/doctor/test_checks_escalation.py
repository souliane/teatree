"""The CLI imports its doctor checks before Django's app registry is ready.

A check that imports a model at module scope crashes every ``t3`` command at start-up, yet passes under pytest,
where Django is already configured; so the import runs in a fresh interpreter.
"""

import subprocess
import sys


def test_the_doctor_checks_import_before_the_app_registry_is_ready() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import teatree.cli.doctor.checks_escalation"],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-2000:]
