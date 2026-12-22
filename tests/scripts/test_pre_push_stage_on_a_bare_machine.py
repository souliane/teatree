"""The pre-push stage passes from a main clone on a machine with no clone registration and no control database."""

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests._git_repo import make_git_repo, run_git
from tests._test_home import home_under

_REPO = Path(__file__).resolve().parents[2]
_COPIED_ROOTS = ("src", "scripts", "hooks", "manage.py", "pyproject.toml")
_FORGE_URL = "https://github.com/acme/widget.git"


def _declared_pre_push_entries() -> dict[str, str]:
    config = yaml.safe_load((_REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    default_stages = config.get("default_stages", [])
    return {
        hook["id"]: hook["entry"]
        for repo in config["repos"]
        for hook in repo["hooks"]
        if {"pre-push", "push"} & set(hook.get("stages", default_stages))
    }


def _copy_tracked_files(destination: Path) -> None:
    listing = subprocess.run(
        ["git", "-C", str(_REPO), "ls-files", "-z", "--", *_COPIED_ROOTS],
        check=True,
        capture_output=True,
    ).stdout
    for name in filter(None, listing.decode().split("\0")):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_REPO / name, target)
    shutil.copy2(_REPO / ".pre-commit-config.yaml", destination / ".pre-commit-config.yaml")


@pytest.fixture(scope="module")
def main_clone(tmp_path_factory: pytest.TempPathFactory) -> Path:
    clone = make_git_repo(tmp_path_factory.mktemp("main-clone"))
    _copy_tracked_files(clone)
    run_git(clone, "remote", "add", "origin", _FORGE_URL)
    run_git(clone, "checkout", "-q", "-b", "feature")
    return clone


@pytest.fixture(scope="module")
def bare_machine_env(tmp_path_factory: pytest.TempPathFactory, main_clone: Path) -> dict[str, str]:
    root = tmp_path_factory.mktemp("bare-machine")
    forge_cli = root / "bin" / "gh"
    forge_cli.parent.mkdir()
    forge_cli.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    forge_cli.chmod(forge_cli.stat().st_mode | stat.S_IEXEC)
    home = home_under(root)
    tip = run_git(main_clone, "rev-parse", "HEAD")
    return {
        "PATH": f"{forge_cli.parent}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(home),
        "PYTHONPATH": str(main_clone / "src"),
        "UV_PROJECT_ENVIRONMENT": sys.prefix,
        "UV_NO_SYNC": "1",
        "UV_OFFLINE": "1",
        "PRE_COMMIT": "1",
        "PRE_COMMIT_REMOTE_NAME": "origin",
        "PRE_COMMIT_REMOTE_URL": _FORGE_URL,
        "PRE_COMMIT_LOCAL_BRANCH": "refs/heads/feature",
        "PRE_COMMIT_REMOTE_BRANCH": "refs/heads/feature",
        "PRE_COMMIT_FROM_REF": "0" * 40,
        "PRE_COMMIT_TO_REF": tip,
    }


@pytest.mark.parametrize("hook_id", sorted(_declared_pre_push_entries()))
def test_a_pre_push_hook_passes_from_a_main_clone_with_no_clone_dir_and_no_database(
    hook_id: str, main_clone: Path, bare_machine_env: dict[str, str]
) -> None:
    assert "FACTORY_CLONE_DIR" not in bare_machine_env

    result = subprocess.run(
        ["bash", "-c", _declared_pre_push_entries()[hook_id]],
        cwd=main_clone,
        env=bare_machine_env,
        input="",
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, f"{hook_id} exited {result.returncode}: {result.stderr[-800:]}"
    assert "UnverifiedCanonicalDbAccessError" not in result.stderr
