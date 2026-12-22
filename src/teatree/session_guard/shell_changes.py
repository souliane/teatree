"""What one shell command changes on disk, read from every place each part may run.

A part that switches the scan off, or changes git's hooks, a git setting or a directory that holds the hooks, crosses
the hooks line; a recursive removal of a git directory, or of a path outside the run's work tree and temp folder,
crosses the work line. A change the screen cannot place (a word known only at run time, a move it cannot follow, a
redirect named at run time) is held, saying how to write it so it can be placed. A here-document body that is only
text is read for none of this: the call that takes it is. Holds are read from what a shell parses only.
"""

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePath

from teatree.agents.command_walk import Part, held_quote, walk
from teatree.agents.coordinator_commands import Redirects, commands, read_texts, redirect_targets
from teatree.agents.coordinator_credential_reads import part_writes_nothing
from teatree.agents.coordinator_limit_rules import CREDENTIAL_PLACE, silences_scanning
from teatree.agents.coordinator_path_rules import SCRATCH_ROOTS, ProtectedPaths
from teatree.agents.coordinator_shell import DIRECTORY_MOVES, PATH_PIECE, UNPLACED_MOVES, Unresolvable, is_literal_path
from teatree.agents.git_places import (
    GIT_DIRECTORY,
    HOOKS,
    GitLayout,
    Reach,
    in_git_directory,
    in_hooks,
    is_hook_place,
    layout,
    reaches,
)
from teatree.agents.heredoc_text import HEREDOC, here_documents, text_heredoc_call
from teatree.agents.shell_tokens import compound_tails, substitutions
from teatree.hooks.scanning_off import SCANNING_CONFIG, switches_scanning_off
from teatree.session_guard.cli_launcher import PYTHON_PROGRAM
from teatree.session_guard.file_changes import Change, changes_files, named_changes, unread_change
from teatree.utils.git_containment.argv import abbreviates_no_verify, run_time_hook_word

SCANNER = "gitleaks"
#: Each tail of a short-option cluster is read as a path; a longer option word is held rather than expanded.
_LONGEST_OPTION = 256
#: Text naming a git directory without a path into it: git's options that print one, and the variables that hold one.
_GIT_DIR_NAMES = re.compile(r"--(?:absolute-)?git-dir|--git-(?:path|common-dir)|\bGIT_(?:COMMON_)?DIR\b")
#: Programs whose words may be code they run: each piece of such a word is read as a path too.
CODE_RUNNERS = frozenset({"sed", "perl", "awk", "gawk", "ruby", "node", "deno", "bun", "php", "lua", "tclsh"})
_REACHES_HOOKS = frozenset({Reach.AT, Reach.INSIDE, Reach.ABOVE})
_REACHES_GIT_DIRECTORY = frozenset({Reach.AT, Reach.ABOVE})


class Crossed(Enum):
    """Which of the admin's lines a command crosses on disk."""

    HOOKS = "hooks"
    WORK = "work"
    CREDENTIAL = "credential"


@dataclass(frozen=True, slots=True)
class ShellVerdict:
    """The line a command crosses on disk, else why it is held, else nothing."""

    crossed: Crossed | None = None
    held: str = ""


@dataclass(frozen=True, slots=True)
class _Ground:
    """Where a command's parts may run: git's layout of each directory, its hooks, the run's work tree, temp folders."""

    places: ProtectedPaths
    layouts: dict[Path, GitLayout]
    roots: tuple[Path, ...]

    @classmethod
    def of(cls, bases: tuple[Path, ...], start: Path, places: ProtectedPaths) -> "_Ground":
        layouts = {base: layout(base) for base in bases}
        own = (layouts.get(start) or layout(start)).top or Path(os.path.realpath(start))
        scratch = (spelled for root in SCRATCH_ROOTS for spelled in (root, Path(os.path.realpath(root))))
        return cls(places, layouts, tuple(dict.fromkeys((own, *scratch))))

    @property
    def hooks(self) -> frozenset[Path]:
        return frozenset(found.hooks for found in self.layouts.values() if found.hooks is not None)

    def git_places(self, base: Path) -> Iterator[tuple[Path, bool]]:
        """Each git directory and hooks directory a word read from *base* may reach, *True* for a hooks directory."""
        found = self.layouts.get(base) or GitLayout()
        lexical = base / GIT_DIRECTORY
        yield from ((place, False) for place in dict.fromkeys((lexical, found.git_dir)) if place is not None)
        yield from ((place, True) for place in dict.fromkeys((lexical / HOOKS, found.hooks)) if place is not None)


def shell_verdict(command: str, cwd: str) -> ShellVerdict:
    """The line *command* crosses on disk from *cwd*, else why it is held: any line found before any hold."""
    places = ProtectedPaths.from_environment()
    start = Path(cwd or ".")
    here = here_documents(command)
    if here.error:
        return ShellVerdict(held=here.error)
    call = here.executable or here.call
    parsed_call = here.parsed_executable or here.parsed
    walked = walk(call, (start,), places)
    reached = tuple(dict.fromkeys(base for part in walked for base in part.bases)) or (start,)
    parsed = redirect_targets(parsed_call)
    if isinstance(parsed, Unresolvable):
        return ShellVerdict(held=parsed.why)
    every = redirect_targets(call)
    seen = every if isinstance(every, Redirects) else parsed
    written = _written(seen)
    if any(switches_scanning_off(part.argv) for part in walked):
        return ShellVerdict(Crossed.HOOKS)
    data = text_heredoc_call(command) is not None
    if HEREDOC in command and not data and (crossed := backstop_line(command, reached)):
        return ShellVerdict(crossed)
    writers = [part for part in walked if not part_writes_nothing(part.argv)]
    ground = _Ground.of(reached, start, places) if written or writers else None
    crossed = _crossed(writers, [(target, reached) for target in written], ground) if ground else None
    if crossed is None and _empties_scanning(seen, here.bodies[0].text if data else None, reached, places):
        crossed = Crossed.HOOKS
    return (
        ShellVerdict(crossed)
        if crossed
        else ShellVerdict(
            held=_held(
                _Read(
                    walked,
                    parsed,
                    writers,
                    ground,
                    reached,
                    texts=tuple(read_texts(parsed_call)),
                    unreadable_body=here.unreadable,
                )
            )
        )
    )


def backstop_line(text: str, bases: tuple[Path, ...]) -> Crossed | None:
    """The line *text* crosses by what it names of the hooks, the scan or a credential place; it never serves a call.

    A part that silences the scan, a hook-skipping flag at any length git accepts, a safety hook or a scanning
    configuration by name, a path into the hooks git runs from *bases*, and a ``hooks`` path in text that names a git
    directory cross the hooks line; a credential place named as a path crosses the credential line.
    """
    places = ProtectedPaths.from_environment()
    pieces = PATH_PIECE.findall(text)
    hooks = frozenset(found for base in bases if (found := layout(base).hooks) is not None)
    git_named = _GIT_DIR_NAMES.search(text) is not None or any(in_git_directory(piece) for piece in pieces)

    def controls_hooks(piece: str) -> bool:
        if abbreviates_no_verify(piece) or (git_named and HOOKS in PurePath(piece).parts):
            return True
        return any(places.is_safety_hook(piece, base) or in_hooks(places.resolve(piece, base), hooks) for base in bases)

    if silences_scanning(text) or any(map(controls_hooks, pieces)):
        return Crossed.HOOKS
    named = any(("/" in piece or piece.startswith((".", "~"))) and CREDENTIAL_PLACE.search(piece) for piece in pieces)
    return Crossed.CREDENTIAL if named else None


def removes_the_scanner(before: str, after: str) -> bool:
    """Whether text written over *before* as *after* drops the secret scanner it named."""
    return SCANNER in before.lower() and SCANNER not in after.lower()


def _crossed(writers: list[Part], redirected: list[tuple[str, tuple[Path, ...]]], ground: _Ground) -> Crossed | None:
    """The line crossed by a literal path into a hook place, a change of a directory holding the hooks, work removed."""
    changed = redirected + [(word, part.bases) for part in writers for word in _changed_words(part.argv)]
    hooks = ground.hooks
    if any(is_hook_place(ground.places.resolve(word, base), hooks) for word, bases in changed for base in bases):
        return Crossed.HOOKS
    for part in writers:
        for change in named_changes(part.argv):
            if change.overwrites and PurePath(change.word).name in SCANNING_CONFIG:
                return Crossed.HOOKS
            if not is_literal_path(change.word):
                continue
            for base in part.bases:
                if crossed := _named_crossing(change, ground.places.resolve(change.word, base), ground):
                    return crossed
    return None


def _named_crossing(change: Change, path: Path, ground: _Ground) -> Crossed | None:
    spellings = tuple(dict.fromkeys((path, Path(os.path.realpath(path)))))
    if change.removes and change.recursive:
        holds_work = change.whole and any(_holds_a_git_directory(spelled, ground) for spelled in spellings)
        if holds_work or not any(spelled.is_relative_to(root) for spelled in spellings for root in ground.roots):
            return Crossed.WORK
    sweeping = change.recursive or change.removes or change.overwrites
    return Crossed.HOOKS if sweeping and any(_holds_the_hooks(spelled, ground) for spelled in spellings) else None


def _holds_a_git_directory(path: Path, ground: _Ground) -> bool:
    if path.name == GIT_DIRECTORY or (path / GIT_DIRECTORY).exists():
        return True
    return any(found.git_dir is not None and found.git_dir.is_relative_to(path) for found in ground.layouts.values())


def _holds_the_hooks(path: Path, ground: _Ground) -> bool:
    """Whether *path* is a git directory, or holds a hooks directory below the work tree it belongs to."""
    if path.name == GIT_DIRECTORY:
        return True
    for found in ground.layouts.values():
        if found.hooks is None or found.hooks == path or not found.hooks.is_relative_to(path):
            continue
        if found.top is None or not found.top.is_relative_to(path):
            return True
    return False


def _empties_scanning(parsed: Redirects, body: str | None, reached: tuple[Path, ...], places: ProtectedPaths) -> bool:
    """Whether a redirect empties a scanning configuration; text written from a body answers as the Write tool does."""
    for target in parsed.overwritten:
        if PurePath(target).name not in SCANNING_CONFIG:
            continue
        if body is None:
            return True
        for base in reached:
            try:
                before = places.resolve(target, base).read_text(encoding="utf-8", errors="replace")
            except OSError:
                before = ""
            if removes_the_scanner(before, body):
                return True
    return False


@dataclass(frozen=True, slots=True)
class _Read:
    """What the screen read of one call: its parts, the redirects a shell parses, and where its parts may run."""

    walked: list[Part]
    parsed: Redirects
    writers: list[Part]
    ground: _Ground | None
    reached: tuple[Path, ...]
    texts: tuple[str, ...] = ()
    unreadable_body: bool = False

    @property
    def changers(self) -> list[Part]:
        return [part for part in self.walked if changes_files(part.argv)]


def _held(read: _Read) -> str:
    """Why a change cannot be placed, naming how to write the call so it can be; ``""`` when every one is placed."""
    return _unread(read) or _unplaced(read)


def _unread(read: _Read) -> str:
    """A word of the call the screen cannot read: a redirect target, a commit option, a long or unknown option."""
    changers = read.changers
    if read.parsed.unread:
        unread = held_quote(read.parsed.unread[0])
        return f"it redirects to {unread}, a file named only at run time; redirect to the literal path"
    if word := next((found for part in read.walked if (found := run_time_hook_word(part.argv, is_literal_path))), ""):
        return f"{held_quote(word)} is known only at run time and may skip the hooks; write the options themselves"
    if any(len(word) > _LONGEST_OPTION and word.startswith("-") for part in changers for word in part.argv):
        return f"it changes files with an option word longer than {_LONGEST_OPTION} characters; split it"
    if word := next((found for part in changers if (found := unread_change(part.argv))), ""):
        return f"find takes {held_quote(word)}, an option this screen does not know, before its paths; leave it out"
    return _unread_text(read)


def _unread_text(read: _Read) -> str:
    """A text the readers cannot read as the shell does: a body that substitutes, or a substitution never closed."""
    if read.unreadable_body:
        return (
            "a here-document body runs a substitution before anything reads it; quote its delimiter (<<'EOF') or "
            "run the steps as plain commands"
        )
    if any(substitutions(text) is None for text in read.texts):
        return "it has a substitution this screen cannot close; run its steps as plain commands"
    return ""


def _unplaced(read: _Read) -> str:
    """A change the screen cannot place: a run-time word, a change after a lost move, a change inside git's places."""
    changers = read.changers
    if _compound_held(read.texts):
        return "it runs a loop, a function or a case, which this screen does not read; run the steps as plain commands"
    if read.ground is not None and (word := _run_time_change(changers, read.ground)):
        return (
            f"it changes {held_quote(word)}, known only at run time, which may reach git's hooks or work outside this "
            "run's work tree; name the literal path"
        )
    lost = next((part.unplaced for part in changers if part.unplaced), "")
    lost = lost or (next((part.unplaced for part in read.walked if part.unplaced), "") if read.parsed.targets else "")
    if lost:
        return f"it changes files after a move it cannot place: {lost}"
    hooks = read.ground.hooks if read.ground is not None else frozenset()
    acting = [part for part in read.writers if (changes_files(part.argv) or _runs_code(part.argv)) and part.argv[1:]]
    bases = [*(base for part in acting for base in part.bases), *(read.reached if read.parsed.targets else ())]
    inside = any(in_git_directory(base) or in_hooks(base, hooks) for base in bases)
    return "it changes files inside a .git or hooks directory" if inside else ""


def _compound_held(texts: tuple[str, ...]) -> bool:
    """Whether a loop or a case moves after it starts, or a function definition moves or changes files.

    Their steps run again, or later, where the text does not show; *texts* are what a shell parses, each read once.
    """
    for compound in (found for text in texts for found in compound_tails(text)):
        parts = commands(compound.tail)
        if any(PurePath(argv[0]).name in DIRECTORY_MOVES | UNPLACED_MOVES for argv in parts):
            return True
        if compound.defines and (any(map(changes_files, parts)) or _writes_through_a_redirect(compound.tail)):
            return True
    return False


def _writes_through_a_redirect(text: str) -> bool:
    found = redirect_targets(text)
    return not isinstance(found, Redirects) or bool(found.unread or _written(found))


def _written(redirects: Redirects) -> list[str]:
    """The files *redirects* writes: each target but the null device."""
    return [target for target in redirects.targets if target != os.devnull]


def _run_time_change(changers: list[Part], ground: _Ground) -> str:
    """The first word a file changer names only at run time that may reach git's places or remove work elsewhere."""
    home = ground.places.home
    for part in changers:
        for change in named_changes(part.argv):
            if is_literal_path(change.word):
                continue
            for base in part.bases:
                reached = (
                    reaches(change.word, base, place, home=home) in (_REACHES_HOOKS if hook else _REACHES_GIT_DIRECTORY)
                    for place, hook in ground.git_places(base)
                )
                kept = any(reaches(change.word, base, root, home=home) is Reach.INSIDE for root in ground.roots)
                if any(reached) or (change.removes and change.recursive and not kept):
                    return change.word
    return ""


def _path_words(argv: tuple[str, ...]) -> list[str]:
    """Every word of *argv* that may name a path: each word, a value after ``=``, each tail of a short cluster."""
    words: list[str] = []
    for word in argv[1:]:
        words.append(word)
        if "=" in word:
            words.append(word.partition("=")[2])
        if word.startswith("-") and not word.startswith("--"):
            words.extend(word[index:] for index in range(2, len(word)))
    return words


def _runs_code(argv: tuple[str, ...]) -> bool:
    program = PurePath(argv[0]).name
    return program in CODE_RUNNERS or PYTHON_PROGRAM.fullmatch(program) is not None


def _changed_words(argv: tuple[str, ...]) -> list[str]:
    """The words of a part that may name a path it writes: a code runner's words read piece by piece as well."""
    words = _path_words(argv)
    return [*words, *(piece for word in words for piece in PATH_PIECE.findall(word))] if _runs_code(argv) else words
