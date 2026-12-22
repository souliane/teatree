"""Here-documents: the one splitter of a command into the call the shell parses and the bodies it feeds that call.

A body is text: what reads it decides what it becomes. One shape is read as text only: a single plain call that only
reads it, its delimiter quoted, the whole logical command (backslash-newlines joined) with no wrapper, pipe, chain or
substitution: ``git commit -F -``, a forge or ``t3`` call with ``--body-file -``, or ``cat`` to the screen or to one
file. Any other body may reach a shell, an interpreter or a substitution.
"""

import re
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import PurePath

from teatree.agents.coordinator_shell import Simple, Unresolvable, read_simple_commands
from teatree.agents.shell_tokens import may_substitute, uses_control_flow, without_reserved_words
from teatree.agents.shell_wrapper import reads_stdin_script, unwrap
from teatree.hooks._shell_lexer import DocumentCommand, ShellWordError, TokenKind, read_shell, unreadable_reason
from teatree.utils.stdin_text import STDIN, argv_reads_stdin

HEREDOC = "<<"
_OUTPUT = re.compile(r"[ \t]>>?[ \t]*[^\s;&|<>()$`'\"\\]+")
_GIT_STDIN = frozenset({"-F", "--file"})
_GIT_STDIN_TEXT = frozenset({"--file=-"})
_BODY_FILE = "--body-file"
_FORGE_CALLS = frozenset({"gh", "glab", "t3"})
#: What an unquoted body runs or joins before its delimiter is read: a substitution, a backtick, a continued line.
_EXPANDS = re.compile(r"\$\(|`|\\$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class Body:
    """One here-document's text; *quoted* when its delimiter is, so the shell expands nothing in it.

    *ambiguous* unless it is the one plain case :func:`here_documents` names: such a body, one never closed, and one a
    shell reads as its script (*shell_fed*) are also read as the commands they may be.
    """

    text: str
    quoted: bool
    terminated: bool = True
    ambiguous: bool = False
    shell_fed: bool = False

    @property
    def read_as_commands(self) -> bool:
        return self.ambiguous or self.shell_fed or not self.terminated

    @property
    def substitutes(self) -> bool:
        """Whether the shell runs a ``$(`` or a backtick in it before anything reads it: an unquoted body with one."""
        return not self.quoted and may_substitute(self.text)


@dataclass(frozen=True, slots=True)
class HereDocuments:
    """*command* as the shell parses it: its call lines, each body removed, and the bodies in order.

    *call* is what may run, every body read as commands included; *parsed* is only the text a shell surely parses, the
    call lines and the bodies a shell reads, never one an interpreter or a reader takes as data.
    """

    call: str
    bodies: tuple[Body, ...] = ()
    parsed_text: str = ""
    executable: str = field(default="", compare=False)
    parsed_executable: str = field(default="", compare=False)
    error: str = field(default="", compare=False)

    @property
    def parsed(self) -> str:
        return self.parsed_text or self.call

    @property
    def unreadable(self) -> bool:
        """Whether a body substitutes: its quotes, comments, escapes and ``<<`` read unlike a command line's."""
        return bool(self.error) or any(body.substitutes for body in self.bodies)


def _document_body(document: DocumentCommand, *, compound: bool) -> Body:
    doc, token = document.body, document.delimiter
    mixed = token.quoted and not (token.raw.startswith("\\") or token.raw[0] == token.raw[-1] in {"'", '"'})
    shell_fed = any(reads_stdin_script(without_reserved_words(argv)) for argv in document.reachable_commands)
    ambiguous = mixed or compound or document.output_substitution
    return Body(doc.body.removesuffix("\n"), doc.quoted, ambiguous=ambiguous, shell_fed=shell_fed)


def here_documents(command: str) -> HereDocuments:
    """Project the common reader's here-documents into the text each screen must examine."""
    if HEREDOC not in command:
        return HereDocuments(command)
    try:
        shell = read_shell(command)
    except ShellWordError as exc:
        return HereDocuments(command, error=str(exc))
    if not shell.documents:
        return HereDocuments(command)
    plain = len(shell.documents) == 1 and not any(
        token.quoted or token.expands or token.value in {"[[", "(("} or "$[" in token.raw
        for index, token in enumerate(shell.tokens)
        if index not in shell.documents
    )
    bodies = []
    heads = shell.document_heads()
    display = []
    parsed = []
    documents = shell.document_commands()
    compound = any(document.piped_to for document in documents) and (
        any(token.kind is TokenKind.OP and token.value == "(" for token in shell.tokens) or uses_control_flow(command)
    )
    for document in documents:
        doc = document.body
        body = _document_body(document, compound=bool(document.piped_to and compound))
        bodies.append(body)
        plain &= not body.read_as_commands and (body.quoted or not _EXPANDS.search(body.text))
        display.append((doc.start, doc.end, ""))
        parsed.append((doc.start, doc.end, doc.body if body.read_as_commands or body.substitutes else ""))
    call = shell.replace_spans(command, display).rstrip("\n") if plain else command
    parsed_call = shell.replace_spans(command, parsed).rstrip("\n")
    executable = shell.replace_spans(
        command, [*heads, *(display if plain else [(doc.start, doc.end, doc.body) for doc in shell.documents.values()])]
    )
    return HereDocuments(
        call,
        tuple(bodies if plain else [replace(body, ambiguous=True) for body in bodies]),
        parsed_text=parsed_call if parsed_call != call else "",
        executable=executable,
        parsed_executable=shell.replace_spans(command, [*heads, *parsed]),
    )


def parsed_simple_commands(command: str) -> list[list[str]]:
    """The simple commands a shell surely parses of *command*: the bodies a shell reads in, redirect files out."""
    text = here_documents(command).parsed_executable or command
    return [list(segment.argv) for segment in read_shell(text).command_segments() if segment.argv]


def is_read_through(text: str) -> bool:
    """Whether the screens read all *text* runs: the lexer splits it and no here-document goes on unread."""
    return not unreadable_reason(text) and not (here_documents(text).bodies and text_heredoc_call(text) is None)


def text_heredoc_call(command: str) -> str | None:
    """The executable call when exactly one quoted document feeds a literal text reader."""
    here = here_documents(command)
    if len(here.bodies) != 1 or not here.bodies[0].quoted or here.bodies[0].read_as_commands:
        return None
    call = here.executable.strip()
    return call if _reads_text_only(call) else None


def _reads_text_only(call: str) -> bool:
    output = _OUTPUT.search(call)
    plain = call if output is None else f"{call[: output.start()]} {call[output.end() :]}"
    parsed = read_simple_commands(plain, allow_redirects=False)
    if isinstance(parsed, Unresolvable) or len(parsed) != 1:
        return False
    argv = parsed[0]
    if tuple(unwrap(list(argv), strict=True).program) != argv:
        return False
    program = PurePath(argv[0]).name
    if program == "cat":
        return len(argv) == 1
    return output is None and _reads_its_text_from_stdin(program, argv)


def _reads_its_text_from_stdin(program: str, argv: Simple) -> bool:
    pairs = list(pairwise(argv))
    if program == "git":
        stdin = any(word in _GIT_STDIN_TEXT for word in argv) or any(
            word in _GIT_STDIN and following == STDIN for word, following in pairs
        )
        return argv[1:2] == ("commit",) and stdin
    body = f"{_BODY_FILE}={STDIN}" in argv or (_BODY_FILE, STDIN) in pairs
    return (program in _FORGE_CALLS and body) or (program == "t3" and argv_reads_stdin(argv[1:]))
