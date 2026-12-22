"""The environment of a child interpreter whose Django reaches the control database a test hands it."""

import os
from pathlib import Path

from teatree.config.control_database import URL_SETTING
from tests.pg_engine.databases import TEST_DB_URL_ENV

_REPO_ROOT = Path(__file__).resolve().parents[1]


def child_django_env(control_db_url: str) -> dict[str, str]:
    pythonpath = os.pathsep.join(
        filter(None, [str(_REPO_ROOT), str(_REPO_ROOT / "src"), os.environ.get("PYTHONPATH", "")])
    )
    return {
        "DJANGO_SETTINGS_MODULE": "tests.django_settings",
        TEST_DB_URL_ENV: control_db_url,
        URL_SETTING: control_db_url,
        "PYTHONPATH": pythonpath,
    }
