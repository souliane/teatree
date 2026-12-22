"""The account's state folders are private at every level, whatever the umask, and refused where another may write."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from teatree.utils.git_containment import control_plane
from teatree.utils.git_containment.drift import Quarantine
from teatree.utils.git_containment.judged_config import COPIES_DIR
from teatree.utils.git_containment.keying import CWD_ROOT_SETTING, STATE_PARTS
from teatree.utils.git_containment.mirror import MirrorRoot
from teatree.utils.git_containment.state_folder import StateFolderError, own_state_folder
from teatree.utils.run import run_allowed_to_fail
from tests._control_plane import enter_control_plane
from tests._git_repo import make_git_repo
from tests._test_home import home_under


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    home = home_under(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(CWD_ROOT_SETTING, str(tmp_path / "workspace"))
    before = os.umask(0o002)
    yield home
    os.umask(before)


def _modes(home: Path, name: str) -> set[int]:
    parts = (*STATE_PARTS, name)
    return {home.joinpath(*parts[:depth]).stat().st_mode & 0o777 for depth in range(1, len(parts) + 1)}


def test_every_level_made_is_private_whatever_the_umask(home: Path) -> None:
    folder = own_state_folder("kept")

    assert folder == home.joinpath(*STATE_PARTS, "kept")
    assert _modes(home, "kept") == {0o700}


@pytest.mark.parametrize("first", ["judged-configuration", "quarantine"])
def test_what_the_containment_keeps_first_leaves_a_place_the_repository_copies_accept(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    if first == "quarantine":
        Quarantine.enter(tmp_path / "repo" / ".git", ["filter.x.clean"])
    else:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv(CWD_ROOT_SETTING, str(tmp_path / "workspace"))
        repo = make_git_repo(tmp_path / "workspace" / "repo")
        assert run_allowed_to_fail(["git", "-C", str(repo), "status"], expected_codes=None).returncode == 0
        assert _modes(home, COPIES_DIR) == {0o700}

    assert MirrorRoot.establish().path.is_dir()


def test_a_level_another_account_may_write_is_refused_and_no_git_starts_there(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".local").mkdir()
    (home / ".local").chmod(0o777)
    with pytest.raises(StateFolderError, match="only it may write"):
        own_state_folder("kept")

    enter_control_plane(monkeypatch)
    repo = make_git_repo(tmp_path / "workspace" / "repo")
    done = run_allowed_to_fail(["git", "-C", str(repo), "status"], expected_codes=None)

    assert done.returncode == control_plane.REFUSED_STATUS
    assert "only this account writes" in done.stderr
