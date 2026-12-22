import sys
from collections.abc import Iterator
from dataclasses import dataclass, field

from teatree.agents.shell_tokens import REPEATING_WORDS, without_reserved_words
from teatree.agents.shell_wrapper import reads_stdin_script
from teatree.hooks._shell_lexer import HeredocBody, ShellWordError, TokenKind, read_shell

MAX_DEPTH = 8
CONCURRENT_OPERATORS = frozenset({"|", "|&", "&"})
CONDITIONAL_WORDS = frozenset({"if", "elif", "else", "case"})
CONDITIONAL_OPERATORS = frozenset({"&&", "||"})
AT_EXIT = sys.maxsize
UnparsableScriptError = ShellWordError


@dataclass
class _Command:
    words: list[str]
    redirects: list[tuple[str, "str | HeredocBody"]]
    group: int = 0
    isolated: bool = False
    after_condition: bool = False
    expanding: list[bool] = field(default_factory=list)


class _Scanner:
    def __init__(self, text: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise UnparsableScriptError
        self.text, self.depth = text, depth
        self.found_writes: list[list[tuple[str, str]]] = []
        self.loose_writes: list[tuple[int, list[tuple[str, str]]]] = []
        self.found: list[list[str]] = []
        self.groups: list[int] = []
        self.group = 0
        self.repeats = False
        self.defines = False
        self.reparses_expansion = False
        self.after_pipe = False
        self.past_condition = False
        self.found_isolated: list[bool] = []
        self.found_after_condition: list[bool] = []
        self.commands: list[_Command] = []
        self.words: list[str] = []
        self.expanding: list[bool] = []
        self.redirects: list[tuple[str, str | HeredocBody]] = []
        self.redirect = ""
        self.parens = 0

    def run(self) -> list[list[str]]:
        shell = read_shell(self.text, preserve_substitution=False)
        for index, token in enumerate(shell.tokens):
            if token.kind is TokenKind.OP:
                if token.value == "(" and self.text.startswith(")", token.start + 1):
                    self.defines = self.repeats = True
                self._operate(token.value)
                continue
            for body in token.substitutions:
                self._nested(body, self.group, after_condition=self.past_condition)
            if self.redirect:
                self.redirects.append((self.redirect, shell.documents.get(index) or token.value))
                self.redirect = ""
            elif not (
                token.value.isdigit()
                and not token.quoted
                and self.text.startswith(("<", ">"), token.start + len(token.raw))
            ):
                self.words.append(token.value)
                self.expanding.append(token.expands)
        self._finish()
        for command in self.commands:
            self._emit(command)
        return self.found

    def _operate(self, operator: str) -> None:
        if "<" in operator or ">" in operator:
            self.redirect = operator
            return
        self._finish(operator)
        self.past_condition |= operator in CONDITIONAL_OPERATORS
        if operator not in CONCURRENT_OPERATORS:
            self.group += 1
        if operator == "(":
            self.parens += 1
        elif operator == ")" and self.parens:
            self.parens -= 1

    def _finish(self, operator: str = "") -> None:
        piped = operator in CONCURRENT_OPERATORS
        if self.words or self.redirects:
            self.repeats |= bool(self.words) and self.words[0] in REPEATING_WORDS
            self.defines |= bool(self.words) and self.words[0] == "function"
            isolated = bool(self.depth or self.parens) or self.after_pipe or piped
            self.past_condition |= bool(CONDITIONAL_WORDS & set(self.words[:1])) or "[[" in self.words
            command = _Command(self.words, self.redirects, self.group, isolated, self.past_condition, self.expanding)
            self.commands.append(command)
        self.after_pipe = piped
        self.words, self.expanding, self.redirects, self.redirect = [], [], [], ""

    def _emit(self, command: _Command) -> None:
        words = without_reserved_words(command.words)
        expanding = command.expanding[len(command.words) - len(words) :]
        writes = [
            (operator, target) for operator, target in command.redirects if ">" in operator and isinstance(target, str)
        ]
        if not words:
            if writes:
                self.loose_writes.append((command.group, writes))
            return
        if words[0] == "eval":
            self.reparses_expansion |= any(expanding[1:])
            self._nested(" ".join(words[1:]), command.group, after_condition=command.after_condition)
        elif words[0] == "trap":
            operands = [
                (word, expands)
                for word, expands in zip(words[1:], expanding[1:], strict=True)
                if word == "-" or not word.startswith("-")
            ]
            body, expands = operands[0] if operands else ("", False)
            self.reparses_expansion |= expands
            self._nested(body, AT_EXIT, after_condition=command.after_condition)
        self._redirected_scripts(command, words)
        self.found.append(words)
        self.groups.append(command.group)
        self.found_writes.append(writes)
        self.found_isolated.append(command.isolated)
        self.found_after_condition.append(command.after_condition)

    def _redirected_scripts(self, command: _Command, words: list[str]) -> None:
        for operator, target in command.redirects:
            reads_script = reads_stdin_script(words)
            if isinstance(target, HeredocBody):
                if reads_script:
                    self._nested(target.body, command.group, after_condition=command.after_condition)
                elif not target.quoted:
                    for body in target.substitutions:
                        self._nested(body, command.group, after_condition=command.after_condition)
            elif operator == "<<<" and isinstance(target, str) and reads_script:
                self._nested(target, command.group, after_condition=command.after_condition)

    def _nested(self, script: str, group: int, *, after_condition: bool) -> None:
        nested = _Scanner(script, self.depth + 1)
        nested.run()
        self._take(nested, group, after_condition=after_condition)

    def _take(self, nested: "_Scanner", group: int, *, after_condition: bool) -> None:
        self.found.extend(nested.found)
        self.groups.extend([group] * len(nested.found))
        self.found_writes.extend(nested.found_writes)
        self.found_isolated.extend(nested.found_isolated)
        self.found_after_condition.extend(after_condition or flag for flag in nested.found_after_condition)
        self.loose_writes.extend((group, writes) for _step, writes in nested.loose_writes)
        self.repeats |= nested.repeats
        self.defines |= nested.defines
        self.reparses_expansion |= nested.reparses_expansion


def parsed_commands(script: str) -> list[list[str]] | None:
    try:
        return _Scanner(script, 0).run()
    except UnparsableScriptError:
        return None


@dataclass(frozen=True, slots=True)
class ParsedScript:
    """Per command: step, writes, run apart, run after a condition; any loop, function, or eval/trap from expansion."""

    commands: list[list[str]]
    steps: list[int]
    writes: list[list[tuple[str, str]]]
    isolated: list[bool]
    after_condition: list[bool]
    repeats: bool
    defines: bool
    reparses_expansion: bool


def commands(script: str) -> Iterator[list[str]]:
    yield from _Scanner(script, 0).run()
