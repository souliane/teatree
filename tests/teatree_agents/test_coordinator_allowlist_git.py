"""Each allowed git read has its own safe flags; any other flag is refused in every spelling.

`git grep -O<cmd>` runs `cmd`, `git diff --ext-diff` runs a configured program and `git log --output=<file>`
writes one, so no list of bad flags is complete: a flag runs only if the verb's table names it.
"""

import pytest

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_classify import classify_tool_call


def _refused(command: str) -> bool:
    return classify_tool_call("Bash", {"command": command}, CLAUDE_VOCABULARY) is not None


@pytest.mark.parametrize(
    "command",
    [
        "git grep -O'touch marker' pattern",
        "git grep -Otouch pattern",
        "git grep -O touch pattern",
        "git grep --open-files-in-pager=touch pattern",
        "git grep --open-files-in-pager touch pattern",
        "git grep --open-f=touch pattern",
        "git grep --open-files-in-p touch pattern",
        "git grep -inOtouch pattern",
        "git grep -nO touch pattern",
        "git grep -n -O pattern",
        "git grep -ie pattern -Otouch",
        "git diff --ext-diff",
        "git diff --ext HEAD",
        "git diff --textconv",
        "git show --ext-diff HEAD",
        "git show --textconv HEAD:README.md",
        "git log --ext-diff -p",
        "git log --output=out.txt",
        "git log --output out.txt",
        "git diff --output=out.txt",
        "git diff --no-index a b",
        "git log --exec=touch",
        "git log --show-signature",
        "git log --open-files-in-pager=touch",
        "git cat-file --textconv HEAD:README.md",
        "git cat-file --filters HEAD:README.md",
        "git cat-file --batch",
        "git blame --contents out.txt README.md",
        "git blame -Otouch README.md",
        "git status --porcelain --exec=touch",
        "git ls-files --exclude-from=out.txt",
        "git ls-files -x '*' ",
        "git rev-parse --git-common-dir --exec=x",
    ],
)
def test_a_git_flag_that_runs_a_program_or_writes_a_file_is_refused_in_every_spelling(command: str) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.pager=touch log",
        "git -c core.fsmonitor=touch status",
        "git --exec-path=/srv/x status",
        "git --git-dir=/srv/x log",
        "git --work-tree=/srv/x status",
        "git --paginate log",
        "git -p log",
        "git -P log",
        "git --config-env=a=b log",
        "git -C",
        "git -C /srv/x/.ssh log",
        "git -C ~/.ssh log",
        "git -C ~/.claude status",
        "git -C ~/.codex log",
        "git -C ../../.gnupg status",
        "git -C/srv/work status",
    ],
)
def test_a_git_option_before_the_subcommand_other_than_a_safe_path_or_no_pager_is_refused(command: str) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "git branch -D feature",
        "git branch --delete feature",
        "git branch -m old new",
        "git branch newbranch",
        "git tag -d v1",
        "git tag v2",
        "git remote add origin https://example.test/x.git",
        "git remote set-url origin https://example.test/x.git",
        "git remote show origin",
        "git stash drop",
        "git stash pop",
        "git reflog expire --all",
        "git reflog delete HEAD@{1}",
        "git worktree add ../w",
        "git config user.name x",
        "git config --list",
        "git push origin main",
        "git commit -m x",
        "git reset --hard",
        "git checkout main",
        "git clean -fd",
        "git fetch --upload-pack=touch origin",
        "git fetch origin --exec=touch",
        "git fetch ext::sh",
        "git log -c",
    ],
)
def test_a_git_form_that_is_not_a_plain_read_is_refused(command: str) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "git diff -- ~/.codex/auth.json",
        "git log -p -- ~/.ssh/config",
        "git show HEAD:.env",
        "git grep token -- ~/.codex",
        "git grep -e token ~/.claude",
        "git ls-files ~/.gnupg",
        "git blame -L 1,5 ~/.config/gh/hosts.yml",
        "git cat-file -p ~/.codex/auth.json",
    ],
)
def test_a_revision_or_path_word_that_names_a_protected_place_is_refused(command: str) -> None:
    assert _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "git grep -e -Zfoo bar",
        "git grep -A 3 pattern",
        "git log -n 3 --oneline",
        "git blame -L 1,5 README.md",
    ],
)
def test_a_flag_that_takes_a_value_keeps_it_from_being_read_as_another_flag(command: str) -> None:
    assert not _refused(command), command


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git status -s -b",
        "git status --porcelain",
        "git status --porcelain=v1 --branch",
        "git log --oneline -n 5",
        "git log --oneline -5",
        "git log -n5 --stat",
        "git log --since='2 days ago' --author=alice",
        "git log --format=%H -n 3",
        "git log --pretty=format:%h --graph --decorate",
        "git log -S needle --oneline",
        "git log -G regex -p",
        "git log --grep=fix -i --all-match",
        "git log main..HEAD",
        "git log HEAD~1",
        "git log -- src",
        "git diff --stat main",
        "git diff --name-only HEAD~1 HEAD",
        "git diff -U5 HEAD",
        "git diff --cached",
        "git diff -w --ignore-blank-lines",
        "git show HEAD --stat",
        "git show HEAD:README.md",
        "git rev-parse --abbrev-ref HEAD",
        "git rev-parse --show-toplevel",
        "git rev-parse --verify HEAD",
        "git rev-list --count main..HEAD",
        "git rev-list -n 3 --no-merges HEAD",
        "git ls-files src",
        "git ls-files --others --exclude-standard",
        "git ls-tree -r --name-only HEAD",
        "git blame -L 1,5 README.md",
        "git blame -w -e README.md",
        "git describe --tags --always",
        "git shortlog -sn",
        "git cat-file -t HEAD",
        "git cat-file -p HEAD",
        "git grep -n pattern src",
        "git grep -in -A3 -B2 foo",
        "git grep -e foo -e bar",
        "git grep -c -w foo -- src",
        "git grep -C3 foo",
        "git grep --count --heading foo",
        "git branch --list",
        "git branch -a",
        "git branch -vv",
        "git branch --contains HEAD",
        "git tag -l",
        "git remote -v",
        "git stash list",
        "git worktree list",
        "git fetch origin",
        "git fetch --all --prune",
        "git -C /srv/work status",
        "git --no-pager log -n 2",
    ],
)
def test_the_reads_a_coordinator_needs_are_allowed(command: str) -> None:
    assert not _refused(command), command
