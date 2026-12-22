"""The git reads the coordinator may run, each with its own list of safe flags.

A flag that runs a program (`grep -O<cmd>`, `diff --ext-diff`, `--textconv`, `--exec`) or writes a file (`--output`)
cannot be listed away, because git also takes a unique prefix of a long option and a short flag attached to its value.
So each verb names the flags it accepts, and any other flag, spelled any way, is refused. A flag consumes the next word
only where git does, so a refused flag is never hidden inside a value.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass

from teatree.agents.coordinator_path_rules import PathChecker

PathCheck = PathChecker
Args = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Flags:
    """What one git verb accepts: long flags without a value, long flags that may carry `=value`, short letters."""

    long_bool: frozenset[str] = frozenset()
    long_eq: frozenset[str] = frozenset()
    short_bool: str = ""
    short_value: str = ""
    short_attached: str = ""
    count: bool = False


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


_LOG_LONG = _names(
    "--oneline --stat --shortstat --numstat --name-only --name-status --summary --graph --no-decorate --abbrev-commit"
    " --no-abbrev-commit --all --first-parent --merges --no-merges --reverse --follow --patch --no-patch --raw"
    " --no-color --color --topo-order --date-order --author-date-order --left-right --cherry-pick --cherry-mark"
    " --no-walk --boundary --relative-date --ignore-all-space --ignore-space-change --all-match --invert-grep"
    " --regexp-ignore-case --extended-regexp --fixed-strings --full-history --simplify-merges --sparse --children"
    " --parents --source --full-diff --patience --minimal --histogram --compact-summary --exit-code --no-renames"
    " --check"
)
_LOG_EQ = _names(
    "--pretty --format --since --until --after --before --author --committer --grep --max-count --skip --date --abbrev"
    " --diff-filter --decorate --find-renames --word-diff --min-parents --max-parents --branches --tags --remotes"
    " --glob --stat"
)
_DIFF_LONG = _names(
    "--stat --shortstat --numstat --name-only --name-status --summary --raw --patch --no-patch --cached --staged"
    " --no-color --color --no-renames --ignore-all-space --ignore-space-change --ignore-blank-lines --minimal"
    " --patience --histogram --full-index --compact-summary --check --exit-code --quiet --merge-base"
)
_DIFF_EQ = _names("--diff-filter --unified --abbrev --find-renames --relative --word-diff --stat")
_LOG = Flags(_LOG_LONG, _LOG_EQ, short_bool="pswbiEF", short_value="n", short_attached="SGU", count=True)
_DIFF = Flags(_DIFF_LONG, _DIFF_EQ, short_bool="pswbuR", short_attached="USG")
_GREP_LONG = _names(
    "--cached --ignore-case --invert-match --word-regexp --extended-regexp --fixed-strings --basic-regexp"
    " --perl-regexp --line-number --column --count --files-with-matches --files-without-match --name-only --heading"
    " --break --full-name --text --null --show-function --function-context --and --or --not --all-match --quiet"
    " --no-color --color"
)
_GREP = Flags(
    _GREP_LONG,
    _names("--max-depth --context --after-context --before-context --threads --color"),
    short_bool="ivwEFGPnIazhHlLcoqpW",
    short_value="eABC",
    count=True,
)
_STATUS = Flags(
    _names("--short --branch --porcelain --long --ignored --no-renames --ahead-behind --no-ahead-behind --show-stash"),
    _names("--porcelain --untracked-files --ignored --column"),
    short_bool="sbvuz",
)
_VERBS: dict[str, Flags] = {
    "status": _STATUS,
    "log": _LOG,
    "show": _LOG,
    "diff": _DIFF,
    "diff-tree": _DIFF,
    "whatchanged": _LOG,
    "grep": _GREP,
    "rev-parse": Flags(
        _names(
            "--show-toplevel --show-prefix --show-cdup --git-dir --absolute-git-dir --is-inside-work-tree"
            " --is-bare-repository --verify --quiet --symbolic --symbolic-full-name --branches --tags --remotes --all"
        ),
        _names("--abbrev-ref --short --abbrev"),
        short_bool="q",
    ),
    "rev-list": Flags(
        _names(
            "--count --all --no-merges --merges --first-parent --reverse --left-right --parents --children"
            " --abbrev-commit --topo-order --date-order --boundary --cherry-pick --cherry-mark --left-only --right-only"
        ),
        _names(
            "--max-count --since --until --after --before --author --committer --grep --skip --min-parents"
            " --max-parents --pretty --format --branches --tags --remotes"
        ),
        short_value="n",
        count=True,
    ),
    "ls-files": Flags(
        _names(
            "--cached --others --ignored --modified --deleted --stage --unmerged --killed --exclude-standard"
            " --full-name --directory --no-empty-directory --eol --deduplicate --error-unmatch"
        ),
        short_bool="coimdsukztv",
    ),
    "ls-tree": Flags(
        _names("--name-only --name-status --full-name --full-tree --long"), _names("--abbrev"), short_bool="rdtlz"
    ),
    "blame": Flags(
        _names("--porcelain --line-porcelain --incremental --show-name --show-number --show-email --root"),
        _names("--date --abbrev"),
        short_bool="lsewpbfntMC",
        short_value="L",
    ),
    "describe": Flags(
        _names("--tags --all --always --long --first-parent --exact-match --contains"),
        _names("--abbrev --match --exclude --candidates --broken --dirty"),
    ),
    "shortlog": Flags(
        _names("--summary --numbered --email --committer --no-merges --merges --all --first-parent"),
        _names("--since --until --after --before --author --grep --group --format"),
        short_bool="snec",
        count=True,
    ),
    "cat-file": Flags(short_bool="tspe"),
    "name-rev": Flags(
        _names("--name-only --tags --no-undefined --always --all"), _names("--refs --exclude"), short_bool=""
    ),
    "show-ref": Flags(_names("--heads --tags --head --verify --dereference --hash --quiet"), _names("--abbrev")),
    "for-each-ref": Flags(
        _names("--shell --perl --python --tcl"), _names("--format --sort --count --contains --merged")
    ),
    "merge-base": Flags(_names("--is-ancestor --octopus --all --fork-point")),
}
_BRANCH_LONG = _names(
    "--list --all --remotes --verbose --show-current --contains --no-contains --merged --no-merged --sort --format"
    " --points-at"
)
_BRANCH = Flags(_BRANCH_LONG, short_bool="larvv")
_TAG = Flags(
    _names("--list --contains --no-contains --merged --no-merged --points-at"),
    _names("--sort --format"),
    short_bool="l",
)
_WORKTREE = Flags(_names("--porcelain --verbose"), short_bool="vz")
_FETCH = Flags(_names("--all --prune --tags --quiet"), short_bool="q")
_REMOTE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_GLOBAL_OK = frozenset({"--no-pager", "--no-optional-locks"})
_NOT_A_READ = "that git form is not a read on the allowlist"


def refused_flag(args: Args, flags: Flags, check: PathCheck, *, walks: bool = False) -> str | None:
    """Why *args* are refused for a verb that accepts *flags*, else ``None``; every other word is a revision or path.

    A verb that *walks* (`grep`) also needs a root inside the allowed roots, for the directory it runs in and for
    every pathspec.
    """
    rest = list(args)
    options_done = False
    if walks and (reason := check.root()):
        return reason
    while rest:
        arg = rest.pop(0)
        if options_done or not arg.startswith("-") or arg == "-":
            if reason := check(arg) or (check.root(arg) if walks else None):
                return reason
        elif arg == "--":
            options_done = True
        elif arg.startswith("--"):
            if not _long_ok(arg, flags):
                return f"git option `{arg}` is not on the allowlist for this subcommand"
        elif not _short_ok(arg[1:], flags, rest):
            return f"git option `{arg}` is not on the allowlist for this subcommand"
    return None


def _long_ok(arg: str, flags: Flags) -> bool:
    name, has_value, _value = arg.partition("=")
    return name in flags.long_eq or (name in flags.long_bool and not has_value)


def _short_ok(body: str, flags: Flags, rest: list[str]) -> bool:
    if flags.count and body.isdigit():
        return True
    for index, letter in enumerate(body):
        if letter in flags.short_bool:
            continue
        if letter in flags.short_attached:
            return True
        if letter in flags.short_value:
            if index == len(body) - 1 and rest:
                rest.pop(0)
            return True
        return False
    return True


def git(args: Args, check: PathCheck) -> str | None:
    rest = list(args)
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if flag == "-C" and rest:
            directory = rest.pop(0)
            if reason := check(directory):
                return reason
            check = check.under(directory)
        elif flag not in _GLOBAL_OK:
            return f"git option `{flag}` before the subcommand is not allowed"
    if not rest:
        return "git needs a read subcommand"
    sub, tail = rest[0], tuple(rest[1:])
    if sub in _VERBS:
        return refused_flag(tail, _VERBS[sub], check, walks=sub == "grep")
    handler = _OTHER.get(sub)
    return handler(tail, check) if handler else f"git `{sub}` is not a read subcommand on the allowlist"


def _branch(tail: Args, check: PathCheck) -> str | None:
    words = [word for word in tail if not word.startswith("-")]
    listing = any(
        word in {"--list", "-l", "-a", "--all", "-r", "--remotes", "--show-current", "--contains"} for word in tail
    )
    if not listing and words:
        return _NOT_A_READ
    return refused_flag(tail, _BRANCH, check)


def _tag(tail: Args, check: PathCheck) -> str | None:
    if not any(word in {"-l", "--list", "--contains", "--points-at"} for word in tail):
        return _NOT_A_READ
    return refused_flag(tail, _TAG, check)


def _remote(tail: Args, check: PathCheck) -> str | None:
    if tail in {("-v",), ("--verbose",)}:
        return None
    del check
    match tail:
        case ("get-url", name) if _REMOTE_NAME.match(name):
            return None
        case _:
            return _NOT_A_READ


def _stash(tail: Args, check: PathCheck) -> str | None:
    if tail[:1] == ("list",):
        return refused_flag(tail[1:], _LOG, check)
    if tail[:1] == ("show",):
        return refused_flag(tail[1:], _DIFF, check)
    return _NOT_A_READ


def _worktree(tail: Args, check: PathCheck) -> str | None:
    return refused_flag(tail[1:], _WORKTREE, check) if tail[:1] == ("list",) else _NOT_A_READ


def _reflog(tail: Args, check: PathCheck) -> str | None:
    if tail[:1] in {("expire",), ("delete",), ("exists",)}:
        return _NOT_A_READ
    return refused_flag(tail[1:] if tail[:1] == ("show",) else tail, _LOG, check)


def _fetch(tail: Args, check: PathCheck) -> str | None:
    words = [word for word in tail if not word.startswith("-")]
    if not all(_REMOTE_NAME.match(word) for word in words):
        return _NOT_A_READ
    return refused_flag(tail, _FETCH, check)


_OTHER: dict[str, Callable[[Args, PathCheck], str | None]] = {
    "branch": _branch,
    "tag": _tag,
    "remote": _remote,
    "stash": _stash,
    "worktree": _worktree,
    "reflog": _reflog,
    "fetch": _fetch,
}
