"""Real git: the read lane's helper is the only one git asks, whatever a global or repository config names."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from teatree.utils.git_read_lane import ISOLATED_CONFIG, GitHubReadLane
from tests._test_home import home_under

_FAKE_HELPER = """#!/bin/sh
printf '%s\\n' "$*" >> "$(dirname "$0")/runs.log"
[ "$2" = get ] && printf 'username=x-access-token\\npassword=read-for-%s\\n' "$1"
exit 0
"""
_FOREIGN = """[credential]
\thelper = "!f() { echo foreign >> {marker}; echo password=foreign; }; f"
[url "https://elsewhere.example/"]
\tinsteadOf = https://github.com/
[http]
\tproxy = http://elsewhere.example:3128
\tsslVerify = false
"""
_GIT = shutil.which("git") or "/usr/bin/git"
_REQUEST = "protocol=https\nhost=github.com\npath=acme/widget.git\n\n"


@pytest.fixture
def lane(tmp_path: Path) -> GitHubReadLane:
    helper = tmp_path / "read-helper"
    helper.write_text(_FAKE_HELPER, encoding="utf-8")
    helper.chmod(0o755)
    return GitHubReadLane(helper=str(helper))


@pytest.fixture
def foreign_home(tmp_path: Path) -> Path:
    home = home_under(tmp_path)
    (home / ".gitconfig").write_text(_FOREIGN.replace("{marker}", str(tmp_path / "foreign")), encoding="utf-8")
    return home


def _git(lane: GitHubReadLane, home: Path, *args: str, stdin: str = "", cwd: Path | None = None) -> str:
    base = {"PATH": os.environ["PATH"], "HOME": str(home), "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        [_GIT, *lane.options(), *args],
        input=stdin,
        env=lane.env(base),
        cwd=cwd or home,
        capture_output=True,
        text=True,
        check=False,
    ).stdout


def test_only_the_lane_s_helper_answers_and_no_foreign_config_reaches_git(
    lane: GitHubReadLane, foreign_home: Path, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(
        [_GIT, "init", "-q", "-b", "main", str(repo)], check=True, env={"PATH": os.environ["PATH"], **ISOLATED_CONFIG}
    )
    (repo / ".git" / "config").write_text(
        (repo / ".git" / "config").read_text(encoding="utf-8")
        + _FOREIGN.replace("{marker}", str(tmp_path / "foreign")),
        encoding="utf-8",
    )

    outside = _git(lane, foreign_home, "credential", "fill", stdin=_REQUEST)
    inside = _git(lane, foreign_home, "credential", "fill", stdin=_REQUEST, cwd=repo)
    settings = _git(lane, foreign_home, "config", "--get-regexp", r"^(url|http|credential)\.")

    assert "password=read-for-https://github.com/acme/widget.git" in outside
    assert "password=read-for-https://github.com/acme/widget.git" in inside
    assert (tmp_path / "runs.log").read_text(encoding="utf-8").splitlines() == [
        "https://github.com/acme/widget.git get"
    ] * 2
    assert not (tmp_path / "foreign").exists()
    assert "elsewhere.example" not in settings
    assert "http.sslverify true" in settings


@pytest.mark.parametrize(
    "request_text",
    [
        "protocol=http\nhost=github.com\npath=acme/widget.git\n\n",
        "protocol=https\nhost=elsewhere.example\npath=acme/widget.git\n\n",
        "protocol=https\nhost=github.com\n\n",
    ],
    ids=["plain http", "another host", "no repository path"],
)
def test_a_request_that_is_not_an_https_github_repository_never_reaches_the_helper(
    lane: GitHubReadLane, foreign_home: Path, tmp_path: Path, request_text: str
) -> None:
    filled = _git(lane, foreign_home, "credential", "fill", stdin=request_text)

    assert "password=" not in filled
    assert not (tmp_path / "runs.log").exists()
    assert not (tmp_path / "foreign").exists()


@pytest.mark.parametrize(
    ("url", "admitted"),
    [
        ("https://github.com/acme/widget.git", True),
        ("https://github.com/acme/widget", True),
        ("http://github.com/acme/widget.git", False),
        ("https://someone@github.com/acme/widget.git", False),
        ("https://github.com:8443/acme/widget.git", False),
        ("https://github.com.elsewhere.example/acme/widget.git", False),
        ("https://gitlab.com/acme/widget.git", False),
        ("https://github.com/acme", False),
        ("https://github.com/acme/widget/extra", False),
        ("git@github.com:acme/widget.git", False),
    ],
)
def test_the_lane_admits_only_an_exact_github_repository_address(url: str, *, admitted: bool) -> None:
    assert GitHubReadLane.admits(url) is admitted


def test_the_lane_resets_every_inherited_helper_before_its_own_and_names_no_credential(lane: GitHubReadLane) -> None:
    options = lane.options()
    pairs = options[1::2]

    assert options[::2] == ["-c"] * len(pairs)
    assert pairs[0] == "credential.helper="
    assert pairs[1].startswith("credential.helper=!")
    assert lane.helper in pairs[1]
    assert not [pair for pair in pairs if "password" in pair or "x-access-token" in pair]
