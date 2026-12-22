"""The listing of a remote logs in with what this process knows, not with a credential helper of its own."""

from collections.abc import Iterator
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

from teatree.cleanup_proof import live_remote
from teatree.utils import git_read_login
from tests._git_repo import make_git_repo, run_git

URL = "https://github.com/acme/shop.git"
LOGIN = {"FACTORY_GITHUB_PUSH_TOKEN": "a-token"}


@pytest.fixture
def _registered() -> Iterator[None]:
    with patch.object(git_read_login, "_registered", [lambda url: LOGIN if url == URL else {}]):
        yield


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    repo = make_git_repo(tmp_path / "shop")
    run_git(repo, "remote", "add", "origin", URL)
    return repo


@pytest.mark.usefixtures("_registered")
def test_git_is_given_the_login_of_the_address_it_lists(clone: Path) -> None:
    answer = CompletedProcess([], 0, "abc\trefs/heads/main\n", "")
    with patch.object(live_remote, "run_with_status", return_value=answer) as listed:
        read = live_remote.read_live_remote(str(clone))
        live_remote.ls_remote(str(clone), "origin")

    assert read.heads == {"origin/main": "abc"}
    assert [LOGIN.items() <= call.kwargs["env"].items() for call in listed.call_args_list] == [True, True]


@pytest.mark.usefixtures("_registered")
def test_a_login_that_cannot_be_looked_up_leaves_git_to_its_helper() -> None:
    def broken(_url: str) -> dict[str, str]:
        raise RuntimeError

    with patch.object(git_read_login, "_registered", [broken]):
        assert git_read_login.read_login_env(URL) == {}
