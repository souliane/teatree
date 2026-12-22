"""How a control-plane git argv is read: its verb, and what its caller says about the hooks of a gate verb.

Only the caller's typed word (:class:`Hooks`) lets a gate verb go without the repository's gate hooks; the words of the
argv never do, since an option's value or a path can spell a flag. The flag git needs is added here, after the verb.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Final, overload

VALUE_OPTIONS: Final = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--attr-source"}
)
GATE_VERBS: Final = frozenset({"commit", "merge", "pull", "push"})
FAST_FORWARD_VERBS: Final = frozenset({"merge", "pull"})
#: The hooks that can stop each gate verb; the hooks git runs after the fact decide nothing.
GATE_HOOKS: Final[Mapping[str, tuple[str, ...]]] = {
    "commit": ("pre-commit", "prepare-commit-msg", "commit-msg"),
    "merge": ("pre-merge-commit", "prepare-commit-msg", "commit-msg"),
    "pull": ("pre-merge-commit", "prepare-commit-msg", "commit-msg", "pre-rebase"),
    "push": ("pre-push",),
}
NO_REPLACE: Final = "--no-replace-objects"
NO_VERIFY: Final = "--no-verify"
#: Git takes any unique prefix of a long option, so ``--no-veri`` is the flag; ``--no-v`` is the shortest spelling.
_NO_VERIFY_SHORTEST: Final = "--no-v"
FAST_FORWARD_ONLY: Final = "--ff-only"
NO_COMMIT: Final = "--no-commit"
END_OF_OPTIONS: Final = "--"


class ArgvRefusalError(ValueError):
    pass


class Hooks(StrEnum):
    """What a caller says about the gate hooks of its commit, merge, pull or push."""

    #: The gates this command answers to already judged it (in a slot, or the caller's own): git runs no hook again.
    RAN_ELSEWHERE = "ran-elsewhere"
    #: A merge or pull that may only fast-forward, so it makes no commit and fires no gate hook.
    FAST_FORWARD_ONLY = "fast-forward-only"
    #: A merge that stops before its commit, so it fires no gate hook; its commit is made and gated after it.
    NO_COMMIT = "no-commit"
    #: A push of a record that changes no file, checked by its caller: no pre-push hook has anything to judge.
    RECORD_ONLY = "record-only"

    def on(self, argv: Iterable[str]) -> "SaidArgv":
        return SaidArgv(argv, self)


class SaidArgv(Sequence[str]):
    """A git argv that carries its caller's word on the hooks of its verb through every runner unchanged."""

    __slots__ = ("_argv", "hooks")

    def __init__(self, argv: Iterable[str], hooks: Hooks) -> None:
        self._argv = tuple(argv)
        self.hooks = hooks

    @overload
    def __getitem__(self, index: int) -> str: ...
    @overload
    def __getitem__(self, index: slice) -> list[str]: ...
    def __getitem__(self, index: int | slice) -> str | list[str]:
        return list(self._argv[index]) if isinstance(index, slice) else self._argv[index]

    def __len__(self) -> int:
        return len(self._argv)

    def __repr__(self) -> str:
        return f"{self.hooks.name}.on({list(self._argv)!r})"


#: The flag each word adds after the verb, and the gate verbs the word fits.
SAID: Final[Mapping[Hooks, tuple[str, frozenset[str]]]] = {
    Hooks.RAN_ELSEWHERE: (NO_VERIFY, GATE_VERBS),
    Hooks.FAST_FORWARD_ONLY: (FAST_FORWARD_ONLY, FAST_FORWARD_VERBS),
    Hooks.NO_COMMIT: (NO_COMMIT, frozenset({"merge"})),
    Hooks.RECORD_ONLY: (NO_VERIFY, frozenset({"push"})),
}


def said(cmd: Sequence[str]) -> Hooks | None:
    return cmd.hooks if isinstance(cmd, SaidArgv) else None


def carried(source: Sequence[str], argv: list[str]) -> Sequence[str]:
    """*argv* built from *source* keeps what *source*'s caller said about its hooks."""
    return hooks.on(argv) if (hooks := said(source)) is not None else argv


#: The whole of a merge that ends one in progress without a commit: git runs no gate hook for it.
ENDS_A_MERGE: Final = frozenset({("merge", "--abort"), ("merge", "--quit")})


def gate_verb(words: Sequence[str]) -> str | None:
    """The gate verb *words* (the verb and what follows it) run, or ``None`` when they can fire no gate hook."""
    return words[0] if words and words[0] in GATE_VERBS and tuple(words) not in ENDS_A_MERGE else None


def is_git(cmd: Sequence[str]) -> bool:
    return bool(cmd) and Path(cmd[0]).name == "git"


def verb_index(cmd: Sequence[str]) -> int | None:
    index = 1
    while index < len(cmd):
        token = cmd[index]
        if token in VALUE_OPTIONS:
            index += 2
        elif not token.startswith("-"):
            return index
        else:
            index += 1
    return None


#: Each gate verb's options that take the next word as their value, and its short letters that take one.
VALUE_TAKING: Final[Mapping[str, frozenset[str]]] = {
    "commit": frozenset(
        {
            "-m",
            "--message",
            "-F",
            "--file",
            "-c",
            "--reedit-message",
            "-C",
            "--reuse-message",
            "-t",
            "--template",
            "--author",
            "--date",
            "--trailer",
            "--fixup",
            "--squash",
            "--cleanup",
            "--pathspec-from-file",
        }
    ),
    "merge": frozenset(
        {"-m", "--message", "-F", "--file", "-s", "--strategy", "-X", "--strategy-option", "--into-name"}
    ),
    "pull": frozenset(
        {"-s", "--strategy", "-X", "--strategy-option", "--depth", "--shallow-since", "--shallow-exclude"}
    ),
    "push": frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"}),
}
SHORT_VALUE_LETTERS: Final[Mapping[str, str]] = {"commit": "mFcCt", "merge": "mFsX", "pull": "sX", "push": "o"}


def _before_the_paths(words: Sequence[str]) -> list[str]:
    return list(words[: words.index(END_OF_OPTIONS)]) if END_OF_OPTIONS in words else list(words)


def _short_cluster_says_no_verify(verb: str, cluster: str) -> tuple[bool, bool]:
    """Whether a short cluster holds commit's ``n``, and whether it ends on a letter that takes the next word."""
    for position, letter in enumerate(cluster):
        if letter == "n" and verb == "commit":
            return True, False
        if letter in SHORT_VALUE_LETTERS[verb]:
            return False, position == len(cluster) - 1
    return False, False


def abbreviates_no_verify(word: str) -> bool:
    name = word.partition("=")[0]
    return len(name) >= len(_NO_VERIFY_SHORTEST) and NO_VERIFY.startswith(name)


def _spells_no_verify(verb: str, options: Sequence[str]) -> bool:
    """The verb's own options, values skipped: a message or a path that spells the flag is a value, not the flag."""
    index = 0
    while index < len(options):
        word = options[index]
        index += 1
        if abbreviates_no_verify(word):
            return True
        if word in VALUE_TAKING[verb]:
            index += 1
        elif word.startswith("-") and not word.startswith("--") and len(word) > 1:
            says, takes_next = _short_cluster_says_no_verify(verb, word[1:])
            if says:
                return True
            index += takes_next
    return False


def names_no_verify(cmd: Sequence[str]) -> bool:
    """Whether a git commit, merge, pull or push in *cmd* skips its hooks: ``--no-verify`` or commit's ``-n``."""
    index = verb_index(cmd)
    verb = gate_verb(cmd[index:]) if index is not None else None
    return verb is not None and index is not None and _spells_no_verify(verb, _before_the_paths(cmd[index + 1 :]))


#: The gate verbs whose hooks run where the command runs; a push's hooks run in the worker's publish job.
LOCAL_GATE_VERBS: Final = frozenset({"commit", "merge"})
#: Global options whose value can point git at other hooks or settings.
_HOOK_GLOBALS: Final = frozenset({"-c", "--config-env", "--git-dir", "--exec-path"})


def run_time_hook_word(cmd: Sequence[str], literal: Callable[[str], bool]) -> str | None:
    """The first word of a commit or merge known only at run time that may be an option skipping its hooks, else None.

    The program word itself, a global option's value that can point git elsewhere, and any of the verb's words before
    ``--`` count; the value of an option that takes one (a message, a file, an author) never becomes an option.
    """
    if len(cmd) > 1 and not literal(cmd[0]) and cmd[1] in LOCAL_GATE_VERBS:
        return cmd[0]
    index = verb_index(cmd) if is_git(cmd) else None
    if index is None or gate_verb(cmd[index:]) not in LOCAL_GATE_VERBS:
        return None
    found = _run_time_global(cmd[1:index], literal)
    options = _option_words(cmd[index], _before_the_paths(cmd[index + 1 :]))
    return found or next((word for word in options if not literal(word)), None)


def _run_time_global(words: Sequence[str], literal: Callable[[str], bool]) -> str | None:
    """A global option known only at run time, or one whose run-time value can point git at other hooks."""
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        name, equals, value = word.partition("=")
        if word in VALUE_OPTIONS:
            value, index = (words[index] if index < len(words) else ""), index + 1
        elif not literal(name if equals else word):
            return word
        if name in _HOOK_GLOBALS and not literal(value):
            return value if word in VALUE_OPTIONS else word
    return None


def _option_words(verb: str, words: Sequence[str]) -> list[str]:
    """The verb's words that may be options, each value of an option that takes one left out."""
    found: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word in VALUE_TAKING[verb]:
            index += 1
        elif word.startswith("--"):
            found.append(word.partition("=")[0])
        elif word.startswith("-"):
            letters = SHORT_VALUE_LETTERS[verb]
            found.append(word[: next((at for at, letter in enumerate(word) if letter in letters), len(word))])
        else:
            found.append(word)
    return found


def with_hooks_word(cmd: Sequence[str]) -> list[str]:
    """The argv git runs: the flag the caller's word needs added after the verb, a flag without the word refused."""
    hooks = said(cmd)
    index = verb_index(cmd)
    if index is None or (verb := gate_verb(cmd[index:])) is None:
        if hooks is not None:
            msg = "only a commit, merge, pull or push takes a word on its hooks"
            raise ArgvRefusalError(msg)
        return list(cmd)
    options = _before_the_paths(cmd[index + 1 :])
    if hooks is None:
        if _spells_no_verify(verb, options):
            msg = f"git {verb} names {NO_VERIFY} itself; a caller whose hooks ran elsewhere says so with Hooks"
            raise ArgvRefusalError(msg)
        return list(cmd)
    flag, verbs = SAID[hooks]
    if verb not in verbs:
        msg = f"git {verb} does not take the word {hooks.value}"
        raise ArgvRefusalError(msg)
    added = [] if flag in options else [flag]
    return [*cmd[: index + 1], *added, *cmd[index + 1 :]]


def exempt(verb: str | None, hooks: Hooks | None) -> bool:
    """Whether a gate verb may run without the repository's gate hooks: only on its caller's word."""
    return hooks is not None and verb in SAID[hooks][1]
