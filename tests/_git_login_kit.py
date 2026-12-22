"""A venue's git config and credential file, and what real ``git credential fill`` answers for gitlab.com."""

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

_ENV_HELPER = '!f() { test "$1" = get && test -n "$GITLAB_TOKEN" && printf "username=oauth2\\npassword=%s\\n" "$GITLAB_TOKEN"; }; f'
_SCOPED = "credential.https://gitlab.com.helper"


def _config(home: Path, *args: str) -> None:
    subprocess.run(["git", "config", "--file", str(home / ".gitconfig"), *args], check=True)


def write_plain_store_config(home: Path) -> None:
    _config(home, "credential.helper", "store")


def write_gitlab_reset_config(home: Path) -> None:
    """What the box carries: the global store helper, then a gitlab.com list that resets it before an env-var helper."""
    write_plain_store_config(home)
    _config(home, "--add", _SCOPED, "")
    _config(home, "--add", _SCOPED, _ENV_HELPER)


def write_gitlab_store_listed_before_reset_config(home: Path) -> None:
    """``store`` is in the gitlab.com list, but ahead of the reset that discards it."""
    write_plain_store_config(home)
    _config(home, "--add", _SCOPED, "store")
    _config(home, "--add", _SCOPED, "")
    _config(home, "--add", _SCOPED, _ENV_HELPER)


@contextmanager
def isolated_git(home: Path) -> Iterator[None]:
    """Git reads only *home*'s config and never prompts, whatever the host's own login is."""
    isolated = {"XDG_CONFIG_HOME": str(home / ".config"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    with patch.dict(os.environ, isolated):
        for unset in ("GITLAB_TOKEN", "GIT_CONFIG_GLOBAL"):
            os.environ.pop(unset, None)
        yield


def _credential(home: Path, verb: str, path: str, extra: str = "") -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        ["git", "credential", verb],
        input="protocol=https\nhost=gitlab.com\n" + (f"path={path}\n" if path else "") + extra + "\n",
        env=env,
        cwd=home,
        capture_output=True,
        text=True,
        check=False,
    )


def credential_fill(home: Path, path: str = "") -> subprocess.CompletedProcess[str]:
    return _credential(home, "fill", path)


def credential_outcome(home: Path, path: str, verb: str) -> subprocess.CompletedProcess[str]:
    return _credential(home, verb, path, "username=oauth2\npassword=a-token\n")


def scoped_helpers(home: Path) -> list[str]:
    done = subprocess.run(
        ["git", "config", "--file", str(home / ".gitconfig"), "--get-all", _SCOPED],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.split("\n")[:-1]
