"""Booting Django from the project settings leaves the task backend to those settings.

A secret read while the settings module is still importing must not set Django up from the settings
defined so far: that nested setup cached the immediate task backend, and every queued task ran inline.
"""

import os
import subprocess
import sys

import pytest

_BOOT = """
import django
django.setup()
from django.tasks import task_backends
print(type(task_backends["default"]).__name__)
"""


@pytest.mark.integration
def test_the_task_backend_is_the_one_the_settings_name() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _BOOT],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "teatree.settings"},
    )

    assert result.stdout.strip().splitlines()[-1] == "DatabaseBackend"
