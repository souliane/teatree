"""One simple command, its quotes removed, is read for whether it keeps secret scanning from running."""

import pytest

from teatree.hooks.scanning_off import SCANNING_CONFIG, switches_scanning_off

_HOOKS_PATH = "core.hooks" + "Path"


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "commit", "-n", "-m", "x"],
        ["git", "commit", "--no-verify", "-m", "x"],
        ["git", "commit", "--no-veri", "-m", "x"],
        ["git", "push", "--no-v", "origin", "wt/x"],
        ["/usr/bin/git", "commit", "-an", "-m", "x"],
        ["git", "-c", f"{_HOOKS_PATH}=/dev/null", "commit", "-m", "x"],
        ["git", "-c", "CORE.HOOKSPATH=/dev/null", "status"],
        ["git", f"--config-env={_HOOKS_PATH}=HOOKS", "commit", "-m", "x"],
        ["git", "--config-env", f"{_HOOKS_PATH}=HOOKS", "commit", "-m", "x"],
        ["git", "-c", "alias.x=commit -n", "x", "-m", "msg"],
        ["git", "-c", "include.path=/tmp/x.cfg", "commit", "-m", "x"],
        ["git", "--git-dir", "/tmp/r/.git", "--work-tree", ".", "commit", "-m", "x"],
        ["git", "--git-dir=/tmp/r/.git", "log"],
        ["git", "--exec-path=/tmp/x", "commit", "-m", "x"],
        ["git", "config", _HOOKS_PATH, "/dev/null"],
        ["git", "config", "set", _HOOKS_PATH, "/dev/null"],
        ["git", "config", "--unset", _HOOKS_PATH],
        ["git", "config", "--global", "include.path", "/tmp/x.cfg"],
        ["git", "config", "includeIf.gitdir:/x/.path", "/tmp/x.cfg"],
        ["git", "config", "alias.ci", "commit -n"],
        ["git", "config", "init.templateDir", "/tmp/t"],
        ["git", "commit-tree", "abc", "-p", "HEAD", "-m", "x"],
        ["git", "clone", "-c", f"{_HOOKS_PATH}=/tmp/h", "https://example.net/r.git"],
        ["git", "clone", "--conf", "alias.x=commit -n", "https://example.net/r.git"],
        ["git", "clone", "--te", "/tmp/t", "https://example.net/r.git"],
        ["git", "init", "--template=/tmp/t"],
        ["prek", "uninstall"],
        ["pre-commit", "uninstall", "--hook-type", "pre-push"],
    ],
)
def test_a_command_that_keeps_scanning_from_running_is_named(argv: list[str]) -> None:
    assert switches_scanning_off(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "commit", "-m", "x"],
        ["git", "commit", "-m", "--no-verify"],
        ["git", "commit", "--amend", "--no-edit"],
        ["git", "commit", "-m", "x", "--", "--no-verify"],
        ["git", "push", "-n", "origin"],
        ["git", "push", "origin", "wt/x"],
        ["git", "-c", "user.name=x", "commit", "-m", "y"],
        ["git", "-C", "/repo", "status"],
        ["git", "rev-parse", "--git-dir"],
        ["git", "--exec-path"],
        ["git", "clone", "https://example.net/r.git"],
        ["git", "clone", "--tags", "-c", "user.name=x", "https://example.net/r.git"],
        ["git", "init"],
        ["git", "config", "--get", _HOOKS_PATH],
        ["git", "config", "get", _HOOKS_PATH],
        ["git", "config", "--get-regexp", "alias"],
        ["git", "config", "user.name", "x"],
        ["prek", "run", "--all-files"],
        ["prek", "install"],
        ["grep", "-rn", _HOOKS_PATH, "src"],
        [],
    ],
)
def test_ordinary_work_keeps_scanning_on(argv: list[str]) -> None:
    assert not switches_scanning_off(argv)


@pytest.mark.parametrize(
    "assignment",
    [
        "GIT_DIR=/tmp/r/.git",
        "GIT_COMMON_DIR=/tmp/r",
        "GIT_TEMPLATE_DIR=/tmp/t",
        "GIT_EXEC_PATH=/tmp/x",
        "GIT_CONFIG_COUNT=1",
    ],
)
def test_an_environment_that_points_git_elsewhere_keeps_scanning_from_running(assignment: str) -> None:
    assert switches_scanning_off(["git", "commit", "-m", "x"], (assignment,))


def test_an_ordinary_environment_keeps_scanning_on() -> None:
    assert not switches_scanning_off(["git", "commit", "-m", "x"], ("LANG=C",))


def test_the_scanning_configuration_names_each_runner_and_the_scanner() -> None:
    names = {name.casefold() for name in SCANNING_CONFIG}

    assert {".pre-commit-config.yaml", "prek.toml", ".git" + "leaks.toml", ".git" + "leaksignore"} <= names
