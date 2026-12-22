import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePath
from typing import Self

from teatree.agents.shell_wrapper import FIND_RUNNERS, program_argv, simple_commands, wrapper_script
from teatree.session_guard.cli_launcher import t3_tokens
from teatree.session_guard.embedded_programs import embedded_programs
from teatree.session_guard.shell_segments import commands

FORGE_VALUE_FLAGS = frozenset(
    {"-R", "--repo", "-X", "--method", "-f", "--raw-field", "-F", "--field", "-H", "--header", "--input", "--hostname"}
    | {"-m", "--message", "-b", "--body", "-t", "--title", "-d", "--description", "-a", "--assignee", "-l", "--label"}
    | {"-q", "--jq", "--body-file"}
)
ARGUMENT_RELAYS = frozenset({"xargs", "parallel"})
# A descriptor duplication such as ``2>&1`` is a redirect; core's plain split would read its digit as a word.
_DESCRIPTOR_DUPLICATION = re.compile(r"(?<![\w$])\d?[<>]&(?:\d+|-)(?![\w$])")


@dataclass(frozen=True, slots=True)
class Argv:
    tokens: list[str]
    prefix: tuple[str, ...] = ()
    relayed: bool = False

    @property
    def program(self) -> str:
        return PurePath(self.tokens[0]).name

    @property
    def relays_arguments(self) -> bool:
        """A program that starts another with words it reads at run time, so that one's command line is not the call."""
        name = self.program.lower()
        return name in ARGUMENT_RELAYS or (name == "find" and bool(FIND_RUNNERS & {t.lower() for t in self.tokens}))

    def words(self, value_flags: frozenset[str] = FORGE_VALUE_FLAGS) -> list[str]:
        words: list[str] = []
        remaining = iter(self.tokens[1:])
        for token in remaining:
            if not token.startswith("-"):
                words.append(token)
            elif token in value_flags:
                next(remaining, None)
        return words

    def options(self, value_flags: frozenset[str] = FORGE_VALUE_FLAGS) -> list[str]:
        found: list[str] = []
        remaining = iter(self.tokens[1:])
        for token in remaining:
            if token.startswith("-"):
                found.append(token)
                if token in value_flags:
                    next(remaining, None)
        return found

    def values(self, *names: str) -> list[str]:
        found: list[str] = []
        for index, token in enumerate(self.tokens):
            name, equals, value = token.partition("=")
            if token in names and index + 1 < len(self.tokens):
                found.append(self.tokens[index + 1])
            elif equals and name in names:
                found.append(value)
            elif (attached := self._attached(token, names)) is not None:
                found.append(attached)
        return found

    # glab, gh, curl and typer all keep the last occurrence of a repeated option
    def option(self, *names: str) -> str:
        return next(reversed(self.values(*names)), "")

    def methods(self, *names: str) -> set[str]:
        return {value.upper() for value in self.values(*names) if value}

    def repeats_any(self, groups: Iterable[Iterable[str]]) -> bool:
        return any(len(self.values(*group)) > 1 for group in groups)

    def present(self, *names: str) -> bool:
        return any(
            token.partition("=")[0] in names or self._attached(token, names) is not None
            for token in self.tokens
            if token.startswith("-")
        )

    @staticmethod
    def _attached(token: str, names: tuple[str, ...]) -> str | None:
        return token[2:] if token[:2] in names and token[1:2] != "-" and token[2:] else None

    @classmethod
    def in_command(cls, command: str, outer: tuple[str, ...] = (), *, relayed: bool = False) -> list[Self]:
        """Every program of the command; one a relay may start, at any depth, is marked ``relayed``."""
        segmented = list(commands(command))
        legacy = [argv for argv in simple_commands(_DESCRIPTOR_DUPLICATION.sub("", command)) if argv not in segmented]
        programs = cls._of(segmented, scan=True, outer=outer, relayed=relayed)
        relays = relayed or any(program.relays_arguments for program in programs)
        return [*programs, *cls._of(legacy, scan=False, outer=outer, relayed=relays)]

    @classmethod
    def _of(cls, argvs: list[list[str]], *, scan: bool, outer: tuple[str, ...], relayed: bool) -> list[Self]:
        programs: list[Self] = []
        for argv in argvs:
            bare = program_argv(argv)
            prefix = (*outer, *argv[: len(argv) - len(bare)])
            if (script := wrapper_script(argv)) is not None:
                programs.extend(cls.in_command(script, prefix, relayed=relayed))
                continue
            program = cls(t3_tokens(bare), prefix, relayed)
            programs.append(program)
            launched = relayed or (bool(program.tokens) and program.relays_arguments)
            for tail in embedded_programs(program.tokens, FORGE_VALUE_FLAGS) if scan and program.tokens else ():
                programs.extend(cls._of([tail], scan=False, outer=prefix, relayed=launched))
        return [program for program in programs if program.tokens]
