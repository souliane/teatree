from pathlib import Path

import pytest

from teatree.utils.git_containment import keying
from tests._git_repo import make_git_repo
from tests._test_home import home_under


@pytest.fixture
def copy_places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home for the copies and a workspace for the checkouts, with the checkouts uncontained."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(keying.CWD_ROOT_SETTING, str(tmp_path / "workspace"))
    home_under(tmp_path)
    return tmp_path


@pytest.fixture
def copied_checkout(copy_places: Path) -> Path:
    return make_git_repo(copy_places / "workspace" / "checkout")
