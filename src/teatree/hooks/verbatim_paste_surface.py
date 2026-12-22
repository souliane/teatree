"""Which Bash commands write text to a repository, and the text they write.

The verbatim operator-paste gate asks this, and nothing about who can read the
repository: a commit message, a raw ``gh``/``glab api`` write, a forge-bound
``curl`` or Python REST call, a ``t3`` writer and the structured ``gh``/``glab``
verbs all put text on a repository surface, private or public.

A chat message is not a repository surface: posting the owner's reply
on their behalf goes to Slack word for word, so ``chat.postMessage`` and the
``t3 … notify`` / ``t3 slack`` verbs stay out of scope.

A heredoc is treated as local only when its output cannot reach a repository
write: it feeds a local interpreter (a ``python3 - <<'EOF'`` script editing files
before a commit), its output is not piped, substituted or redirected, the script
starts no process and opens no network connection, and no repository write in the
command takes its body from stdin, a file, a field or a variable. Every other
heredoc stays in the returned text.

The command grammar is the shared publish parser's (:mod:`_command_parser`,
:mod:`_publish_detection`); this module only narrows it to repository writes.
"""

import ast
import re
from pathlib import Path, PurePosixPath
from typing import Final
from urllib.parse import unquote_plus

from teatree.hooks._body_file_resolution import BODY_FILE_FLAG_NAMES, BodyDocument, body_documents
from teatree.hooks._command_parser import API_FIELD_FLAGS, extract_bash_payload
from teatree.hooks._forge_write_detection import command_has_forge_free_text_publish
from teatree.hooks._parser_primitives import canonical_leader
from teatree.hooks._program_start import strip_wrapper_prefix
from teatree.hooks._publish_detection import (
    command_has_interpreter_forge_transport,
    command_has_token_aware_publish_surface,
    extract_title_fragments,
    segment_is_substring_publish,
    segment_word_lists,
)
from teatree.hooks._python_rest_detection import command_has_python_rest_publish_surface
from teatree.utils.stdin_text import argv_reads_stdin

_REPOSITORY_LEADERS: Final[frozenset[str]] = frozenset({"gh", "glab", "git"})
_LOCAL_INTERPRETER: Final[re.Pattern[str]] = re.compile(r"(?:python[\d.]*|node|ruby|perl)")
_OUTPUT_ROUTED: Final[re.Pattern[str]] = re.compile(r"[|>`]|\$\(")
_STARTS_A_PROCESS_OR_CONNECTION: Final[re.Pattern[str]] = re.compile(
    r"subprocess|\bos\.(?:system|popen|exec|spawn|fork)|\bpty\b|child_process|\bexecSync|\bspawn|"
    r"\bsystem\s*\(|\bexec\s*\(|open3|urllib|requests|httpx|http\.client|aiohttp|socket|"
    r"\bfetch\s*\(|Net::HTTP|LWP"
)
_BACKTICK_RUNS_A_COMMAND: Final[frozenset[str]] = frozenset({"ruby", "perl"})
_BODY_SOURCE_FLAGS: Final[frozenset[str]] = BODY_FILE_FLAG_NAMES | API_FIELD_FLAGS | {"--input", "--template", "-T"}
_BODY_SOURCE_SHORT_LETTERS: Final[frozenset[str]] = frozenset(
    flag[1] for flag in _BODY_SOURCE_FLAGS if not flag.startswith("--")
)

#: ``t3`` verbs that write to a pull request, an issue or a review thread.
_T3_REPOSITORY_VERBS: Final[tuple[str, ...]] = (
    "review post-comment",
    "ticket comment",
    "ticket create-sub",
    "publish pr-body",
    "publish pr-title",
    "publish issue-body",
    "publish comment",
)

#: A ``name=value`` form field, as ``curl -d`` / ``--data-urlencode`` and ``glab api -f`` send it.
_FORM_FIELD: Final[re.Pattern[str]] = re.compile(r"^[\w.\[\]-]+=(.+)$", re.MULTILINE)


def _string_literals(part: str) -> list[str]:
    try:
        tree = ast.parse(part)
    except (SyntaxError, ValueError):
        return []
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _decoded_values(part: str) -> list[str]:
    """Form-field values and JSON / Python string literals, each on its own line so a quote inside them reads as one."""
    return [*(unquote_plus(value) for value in _FORM_FIELD.findall(part)), *_string_literals(part)]


def _segment_writes_to_a_repository(words: list[str]) -> bool:
    rest = strip_wrapper_prefix(words)
    if not rest:
        return False
    leader = canonical_leader(rest[0])
    if leader in _REPOSITORY_LEADERS:
        return segment_is_substring_publish(words)
    if PurePosixPath(rest[0]).name == "t3":
        joined = " ".join(rest)
        return any(verb in joined for verb in _T3_REPOSITORY_VERBS)
    return False


def writes_to_a_repository(command: str) -> bool:
    """Whether *command* writes text to a pull request, an issue, a review thread or a commit."""
    return (
        any(_segment_writes_to_a_repository(words) for words in segment_word_lists(command))
        or command_has_token_aware_publish_surface(command)
        or command_has_python_rest_publish_surface(command)
        or command_has_forge_free_text_publish(command)
        or command_has_interpreter_forge_transport(command)
    )


def _word_takes_body_from_elsewhere(word: str) -> bool:
    if argv_reads_stdin([word]) or word.startswith("@") or "$" in word or "`" in word:
        return True
    if word.startswith("--"):
        return any(word == flag or word.startswith(f"{flag}=") for flag in _BODY_SOURCE_FLAGS)
    return word.startswith("-") and any(letter in word[1:] for letter in _BODY_SOURCE_SHORT_LETTERS)


def _a_body_may_come_from_elsewhere(command: str) -> bool:
    return (
        any(_word_takes_body_from_elsewhere(word) for words in segment_word_lists(command) for word in words)
        or command_has_python_rest_publish_surface(command)
        or command_has_interpreter_forge_transport(command)
    )


def _feeds_a_local_script(command: str, doc: BodyDocument) -> bool:
    line_start = command.rfind("\n", 0, doc.head) + 1
    consumer = strip_wrapper_prefix(list(doc.consumer))
    interpreter = PurePosixPath(consumer[0]).name if consumer else ""
    script = doc.body.body
    outside = command[: doc.segment_start] + command[doc.head_end : doc.body.start] + command[doc.body.end :]
    return (
        _LOCAL_INTERPRETER.fullmatch(interpreter) is not None
        and _OUTPUT_ROUTED.search(command[line_start : doc.body.start]) is None
        and _STARTS_A_PROCESS_OR_CONNECTION.search(script) is None
        and not (interpreter in _BACKTICK_RUNS_A_COMMAND and ("`" in script or "qx" in script))
        and not writes_to_a_repository(script)
        and not _a_body_may_come_from_elsewhere(outside)
    )


def _without_local_scripts(command: str) -> str:
    for doc in reversed(list(body_documents(command))):
        if not doc.target and _feeds_a_local_script(command, doc):
            command = command[: doc.head] + command[doc.head_end : doc.body.start] + command[doc.body.end :]

    return command


def repository_write_text(command: str, cwd: Path | None) -> str | None:
    """The text *command* writes to a repository, ``None`` when it writes none.

    A body the parser cannot resolve (a missing body file, an unexpanded
    ``$VAR``, a stdin body) carries the fail-closed sentinel, so the caller can
    tell an unreadable body from a clean one.
    """
    if not writes_to_a_repository(command):
        return None
    command = _without_local_scripts(command)
    parts = [
        part
        for part in (
            extract_bash_payload(command, fail_closed_body_file=True, cwd=cwd),
            *extract_title_fragments(command),
        )
        if part
    ]
    return "\n".join([*parts, *(value for part in parts for value in _decoded_values(part))])
