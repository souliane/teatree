"""The HOME a test or a kit runs under: ``<root>/home``, made by whichever asks for it first.

The root conftest's ``isolated_test_process_env`` makes ``tmp_path/home`` for every test, and a kit built on
``tmp_path`` reuses it; a kit built on a sub-root of ``tmp_path`` makes its own.
"""

from pathlib import Path


def home_under(root: Path) -> Path:
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    return home
