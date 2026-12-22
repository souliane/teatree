"""Repository copies under a test's own home, filled from checkouts in its own workspace folder."""

import os
from pathlib import Path

import pytest

from teatree.utils import git_forge
from teatree.utils.git_containment import mirror
from teatree.utils.git_containment.mirror import Limits, Mirror, MirrorRoot
from tests._git_repo import run_git

FORGE_URL = "https://github.com/acme/widget.git"


def serve_forge_address(places: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The local folder an invented GitHub repository is served from, named in ``$HOME/.gitconfig`` (set HOME first)."""
    account = Path(os.environ["HOME"]) / ".gitconfig"
    account.write_text(f'[url "file://{places}/forge/"]\n\tinsteadOf = https://github.com/\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(account))
    monkeypatch.setattr(mirror, "SETTINGS", (*mirror.SETTINGS, ("protocol.file.allow", "always")))
    return places / "forge" / "acme" / "widget.git"


def stand_local_paths_for_the_forge(monkeypatch: pytest.MonkeyPatch) -> None:
    """A local bare repository is the forge: its path passes as the address a copy lists, fetches and pushes."""
    from_url = classmethod(lambda address, url: address(url, "github.com/acme/widget"))
    monkeypatch.setattr(git_forge.ForgeAddress, "from_url", from_url)
    monkeypatch.setattr(mirror, "SETTINGS", (*mirror.SETTINGS, ("protocol.file.allow", "always")))


def head(repo: Path) -> str:
    return run_git(repo, "rev-parse", "HEAD")


def new_copy(name: str = "owner/project", limits: Limits | None = None) -> Mirror:
    root = MirrorRoot.establish()
    return Mirror(root, name, limits) if limits is not None else Mirror(root, name)


def in_copy(copy: Mirror, *args: str) -> str:
    return run_git(copy.root.path, "--git-dir", str(copy.path), *args, check=False)
