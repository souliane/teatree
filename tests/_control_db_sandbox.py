"""Run the suite on a throwaway data home, never the host's control database or its mounted secrets."""

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from teatree.config.control_database import URL_SETTING
from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING

REPO_ROOT = Path(__file__).resolve().parents[1]


# tryfirst: pytest-django imports the test settings in this same hook, and teatree.paths resolves the data home then.
@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    sandbox = tempfile.mkdtemp(prefix="factory-tests-data-")
    early_config.add_cleanup(lambda: shutil.rmtree(sandbox, ignore_errors=True))
    os.environ["XDG_DATA_HOME"] = sandbox
    os.environ.pop("T3_CONFIG_DB", None)
    os.environ.pop(URL_SETTING, None)
    os.environ.pop(MOUNT_DIR_SETTING, None)
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), os.environ.get("PYTHONPATH", "")]))
