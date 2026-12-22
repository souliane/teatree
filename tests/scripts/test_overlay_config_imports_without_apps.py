"""The overlay class is imported while settings load, before the app registry is ready, so it may not import models."""

import os
import subprocess
import sys


def test_the_default_config_imports_before_the_app_registry_is_ready() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import teatree.seam_default.config"],
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "teatree.settings"},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr[-600:]
