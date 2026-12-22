"""Git's own places: its directory, the hooks it runs and the settings that name them, and what a word may reach."""

import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from teatree.agents.git_places import (
    Reach,
    hook_directories,
    in_git_directory,
    in_hooks,
    is_hook_place,
    layout,
    reaches,
)
from teatree.session_guard.deny_list import SCANNING_OFF, fixed_refusal
from tests._git_repo import make_git_repo, run_git

HOME = Path("/home/u")
REPO = Path("/srv/repo")
GIT = REPO / ".git"
HOOKS = GIT / "hooks"


@pytest.mark.parametrize(
    ("path", "inside"),
    [(".git/config", True), ("/srv/repo/.git", True), ("wt/.git", True), ("src/x.git", False), (".gitignore", False)],
)
def test_a_path_is_inside_a_git_directory_by_its_components(path: str, *, inside: bool) -> None:
    assert in_git_directory(path) is inside


@pytest.mark.parametrize(
    ("path", "place"),
    [
        (".git/hooks/pre-commit", True),
        (".git/config", True),
        (".git/worktrees/w/config.worktree", True),
        (".git/info/attributes", True),
        ("/home/u/.gitconfig", True),
        ("/home/u/.config/git/config", True),
        (".git/index.lock", False),
        (".git/HEAD", False),
        ("hooks/scripts/hook_router.py", False),
        ("src/teatree/hooks/x.py", False),
        ("fix .git/hooks handling", False),
    ],
)
def test_a_hook_place_is_git_hooks_or_a_setting_that_names_them(path: str, *, place: bool) -> None:
    assert is_hook_place(path) is place


def test_a_path_below_the_hooks_git_was_told_to_use_is_a_hook_place() -> None:
    assert in_hooks(Path("/srv/repo/guards/pre-commit"), frozenset({Path("/srv/repo/guards")}))
    assert is_hook_place("/srv/repo/guards/pre-commit", frozenset({Path("/srv/repo/guards")}))
    assert not in_hooks(Path("/srv/repo/notes/pre-commit"), frozenset({Path("/srv/repo/guards")}))


def test_git_says_where_its_directory_its_hooks_and_its_work_tree_are(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", "guards"], check=True, env=env)
    real = Path(os.path.realpath(repo))

    found = layout(repo)

    assert (found.top, found.git_dir, found.hooks) == (real, real / ".git", real / "guards")
    assert hook_directories([repo, tmp_path]) == frozenset({real / "guards"})
    assert layout(tmp_path).top is None
    assert layout(repo / ".git") == replace(found, top=None, hooks=real / ".git" / "guards")


@pytest.mark.parametrize("setting", ["", "guards"])
def test_a_reader_that_pins_the_hooks_to_nowhere_still_learns_where_they_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    if setting:
        run_git(repo, "config", "core.hooksPath", setting)
    for name, value in (("COUNT", "1"), ("KEY_0", "core.hooksPath"), ("VALUE_0", os.devnull)):
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)

    assert layout(repo).hooks == (repo.resolve() / setting if setting else repo.resolve() / ".git/hooks")
    assert fixed_refusal("Bash", {"command": "(ss -ltn 2>/dev/null) | head -20"}, str(repo)) is None
    assert fixed_refusal("Bash", {"command": "echo x > .git/hooks/pre-commit"}, str(repo)) == SCANNING_OFF


@pytest.mark.parametrize(
    ("word", "place", "reach"),
    [
        ("*.pyc", GIT, Reach.NONE),
        ("build/*", GIT, Reach.NONE),
        ("*", GIT, Reach.AT),
        (".g*t/ho*ks", HOOKS, Reach.AT),
        (".git/hook?", HOOKS, Reach.AT),
        (".git/{hooks,x}", HOOKS, Reach.AT),
        (".git/*.lock", GIT, Reach.INSIDE),
        (".git/*.lock", HOOKS, Reach.NONE),
        ("*", HOOKS, Reach.ABOVE),
        ("$d/hooks", HOOKS, Reach.AT),
        ("/tmp/x-$$.log", GIT, Reach.NONE),
        ("~/x-$$", GIT, Reach.NONE),
        ("..", GIT, Reach.ABOVE),
        ("sub/../.git", GIT, Reach.AT),
        (".git/hooks/pre-commit", HOOKS, Reach.INSIDE),
    ],
)
def test_a_word_reaches_a_place_by_what_its_run_time_parts_may_expand_to(word: str, place: Path, reach: Reach) -> None:
    assert reaches(word, REPO, place, home=HOME) is reach
