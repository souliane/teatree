"""A git command that discards a whole working tree is refused; every other git call passes.

``git reset --hard`` overwrites every tracked change and ``git clean`` deletes every
untracked file, and no reflog keeps either. Both directions are pinned: the discard shapes deny,
and the neighbouring safe forms, dry runs and quoted mentions pass.
"""

import pytest

from teatree.hooks.git_commands import GIT_COMMANDS
from teatree.hooks.whole_tree_discard_detect import (
    DENY_REASON,
    AliasUnreadable,
    CheckoutUnresolved,
    whole_tree_discard_deny_reason,
)

_ALIASES = {
    "wipe": "reset --hard",
    "nuke": "clean -fdx",
    "c": "clean",
    "r": "reset",
    "w": "!git reset --hard",
    "wr": "!git reset",
    "outer": "inner",
    "inner": "reset --hard origin/main",
    "st": "status",
    "lg": "log --oneline",
}


def _reader(directory: str, name: str) -> str | None:
    assert directory in {"", "/tmp/wt"}
    return _ALIASES.get(name)


def _unreadable(_directory: str, name: str) -> str | None:
    raise AliasUnreadable(f"alias.{name}: config file unreadable")


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard",
        "git reset --hard origin/main",
        "(git reset --hard)",
        '(cd "$WT" && git reset --hard)',
        "git reset --hard>/dev/null",
        "git reset --hard 2>&1",
        "case x in a) git reset --hard;; esac",
        "git submodule foreach --recursive git reset --hard",
        "git submodule --quiet foreach 'git clean -xfd'",
        "git -C /tmp/wt reset HEAD~1 --hard",
        "git clean -f",
        "git clean -fd",
        "git clean -xdf",
        "git clean --force -d",
        "cd /tmp/wt && git clean -fdx",
        "git status; git reset --hard HEAD",
        "echo $(git reset --hard)",
        "git reset --ha",
        "git reset --har origin/main",
        "git clean",
        "git clean -d",
        "git clean -i",
        "git clean --inter",
        "git -c clean.requireForce=false clean -d",
        "git clean -fden",
        "git clean -fn --no-dry-run",
        "git clean -f -- -n",
        "git clean -n --no -f",
        "git clean -nZ",
        "/usr/bin/git reset --hard",
        "env -S 'git reset --hard'",
        "env -S 'git clean -fd' extra",
        "sudo /usr/local/bin/git clean -fd",
        "bash -c 'git clean -fd'",
        'sh -lc "cd /tmp/wt && git reset --hard"',
        "eval 'git reset --hard origin/main'",
        "timeout 60 bash -c \"bash -c 'git clean -xdf'\"",
    ],
)
def test_a_whole_tree_discard_is_refused(command: str) -> None:
    assert whole_tree_discard_deny_reason(command) == DENY_REASON


@pytest.mark.parametrize(
    "command",
    [
        "git reset --soft HEAD~1",
        "git reset --keep origin/main",
        "git reset HEAD -- src/app.py",
        "git clean -n",
        "git clean -nd",
        "git clean --dry-run -f",
        "git clean -fn",
        "git status",
        "git commit -m 'never git reset --hard here'",
        "grep -rn 'git clean -fd' docs",
        "git clean --dry -d",
        "git clean -nde build",
        "git clean --dry-run --exclude=n",
        "git clean -n -e -f",
        "bash -c 'git status'",
        "bash -c \"git commit -m 'never git reset --hard here'\"",
        "/usr/bin/git reset --keep origin/main",
        "",
    ],
)
def test_every_other_command_passes(command: str) -> None:
    assert whole_tree_discard_deny_reason(command) is None


@pytest.mark.parametrize(
    "command",
    [
        'git reset --hard "unterminated',
        "git clean -fd 'open",
        "g'it' re\\set --hard \"x",
        'g${e}it clean -f "x',
        "g$(x)it re's'et --hard \"",
        'echo "unterminated',
    ],
)
def test_an_unreadable_command_is_refused(command: str) -> None:
    reason = whole_tree_discard_deny_reason(command)
    assert reason is not None
    assert "Unreadable shell command" in reason


def test_the_reason_names_the_safe_forms() -> None:
    assert "git reset --keep" in DENY_REASON
    assert "git clean -n" in DENY_REASON


@pytest.mark.parametrize(
    "command",
    [
        "git wipe",
        "git nuke",
        "git c -d",
        "git r --hard",
        "git w",
        "git wr --hard",
        "git outer",
        "git -C /tmp/wt wipe",
        "git -c alias.x='reset --hard' x",
        "git -c alias.X='clean -f' X",
        "git -c alias.y='!git clean -fd' y",
    ],
)
def test_an_alias_that_expands_to_a_whole_tree_discard_is_refused(command: str) -> None:
    assert whole_tree_discard_deny_reason(command, alias=_reader) == DENY_REASON


@pytest.mark.parametrize(
    "command",
    ["git st", "git lg -5", "git c -n", "git unknown-alias", "git -c alias.x=status x", "git r --keep HEAD~1"],
)
def test_an_alias_that_discards_nothing_passes(command: str) -> None:
    assert whole_tree_discard_deny_reason(command, alias=_reader) is None


def test_an_alias_the_guard_cannot_read_is_refused_naming_why() -> None:
    reason = whole_tree_discard_deny_reason("git wipe", alias=_unreadable)

    assert reason is not None
    assert "config file unreadable" in reason


def test_a_builtin_subcommand_is_never_looked_up_as_an_alias() -> None:
    for command in ("git status", "git commit -m 'x'", "git push origin HEAD", "git log -1"):
        assert whole_tree_discard_deny_reason(command, alias=_unreadable) is None


def test_an_alias_given_through_the_environment_is_refused_as_unreadable() -> None:
    reason = whole_tree_discard_deny_reason("git --config-env=alias.x=WIPE x", alias=_reader)

    assert reason is not None
    assert reason != DENY_REASON


def _no_lookup(_directory: str, name: str) -> str | None:
    pytest.fail(f"`{name}` is a git command, yet it was looked up as an alias")


def _unresolved(directory: str, name: str) -> str | None:
    raise CheckoutUnresolved(f"{directory!r} names no checkout the guard can find")


@pytest.mark.parametrize("name", sorted(GIT_COMMANDS - {"clean"}))
def test_every_command_git_runs_itself_passes_without_an_alias_lookup(name: str) -> None:
    assert whole_tree_discard_deny_reason(f'git -C "$WT" {name}', alias=_no_lookup) is None


_EVERYDAY = (
    "(cd sub && git status)",
    "git status>/dev/null",
    "git submodule update --init --recursive",
    "git submodule foreach --recursive git clean -n",
    "git submodule foreach 'git status --short'",
    'git -C "$WT" cat-file -e HEAD:src/app.py',
    "git -C ~/x for-each-ref --format='%(refname)' refs/heads",
    "git check-ignore -q build/",
    "git cherry -v origin/main",
    "git merge-tree --write-tree origin/main HEAD",
    "git status --porcelain=v1",
    "git diff --stat origin/main...HEAD",
    "git log --oneline -20",
    "git show HEAD:README.md",
    "git rev-parse --abbrev-ref HEAD",
    "git rev-list --count origin/main..HEAD",
    "git fetch origin main",
    "git worktree list --porcelain",
    "git branch -vv",
    "git ls-files -m",
    "git blame -L 1,20 src/app.py",
    "git grep -n needle -- src",
    "git stash list",
    "git reset --soft HEAD~1",
    "git reset --keep origin/main",
    "git clean -n -d",
    "git commit -m 'never git reset --hard here'",
    "git push origin HEAD",
    "git merge --no-ff origin/main",
    "git checkout -b topic",
    "git switch main",
    "git restore --staged src/app.py",
    "git add src/app.py",
    "git describe --tags --always",
    "git name-rev HEAD",
    "git symbolic-ref --short HEAD",
    "git config --get user.email",
    "git remote -v",
    "git tag -l",
    "git count-objects -v",
    "git range-diff origin/main...HEAD",
    'git -C "$WT" diff-tree --no-commit-id -r HEAD',
    'git -C "$WT" update-index --refresh',
    'git -C "$WT" merge-base --is-ancestor origin/main HEAD',
    'git -C "$(pwd)/sub" show-branch',
    "git --no-pager log -1 --format=%H",
)


@pytest.mark.parametrize("command", _EVERYDAY)
def test_everyday_git_passes_without_an_alias_lookup(command: str) -> None:
    assert whole_tree_discard_deny_reason(command, alias=_no_lookup) is None


@pytest.mark.parametrize(
    "command", ['git -C "$WT" lfs ls-files', 'git -C "$WT" lfs pull', "git -C ~/x frobnicate --stat"]
)
def test_an_unknown_word_in_a_checkout_it_cannot_find_passes_when_nothing_after_it_could_discard(command: str) -> None:
    assert whole_tree_discard_deny_reason(command, alias=_unresolved) is None


@pytest.mark.parametrize(
    "command", ['git -C "$WT" x --hard', 'git -C "$WT" x -fdx', 'git -C "$WT" x --force', 'git -C "$WT" x clean']
)
def test_an_unknown_word_in_a_checkout_it_cannot_find_is_refused_when_what_follows_could_discard(command: str) -> None:
    reason = whole_tree_discard_deny_reason(command, alias=_unresolved)

    assert reason is not None
    assert "could not be read" in reason
