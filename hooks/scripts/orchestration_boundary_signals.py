"""Shared command and origin signals for orchestration boundary hooks."""

import re
import sys
from functools import lru_cache
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from teatree.hooks._shell_lexer import DocumentCommand
    from teatree.hooks.shell_tokens import Token

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("orchestration_boundary_signals", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.orchestration_boundary_signals", sys.modules[__name__])


DISPATCH_TOOLS = frozenset({"Agent", "Task"})


def call_is_from_subagent(data: dict) -> bool:
    """True when the gated tool call originates from a sub-agent.

    Main-vs-sub-agent signal. The PreToolUse payload's
    ``transcript_path`` ALWAYS points at the PARENT session transcript, even for
    a sub-agent's tool call (a sub-agent's own turns live in a separate
    ``…/subagents/agent-<id>.jsonl`` the hook never receives), and the parent
    transcript's tail entries carry ``isSidechain: false`` — so a
    transcript-``isSidechain`` read MISDETECTS every genuine sub-agent as the
    main agent. The reliable signal is on the payload itself: a sub-agent call
    carries a non-empty ``agent_id`` (and ``agent_type``); a main-agent call
    omits it. Empty/absent ``agent_id`` ⇒ main agent.
    """
    return bool(data.get("agent_id"))


COMMAND_HEAD = (
    r"(?:^|[;&|\n(){}])[^\S\n]*(?:(?:then|else|elif|do|if|until|while|!)\s+)*"
    r"(?:(?:\d?>{1,2}|\d?<)\s*[^\s<>|;&]+\s+)*(?:\w+=\S+\s+)*"
    r"(?:(?:command(?!\s+-[vV](?:\s|$))|exec|(?:/(?:[\w.-]+/)+)?time|nohup|watch)(?:\s+-\S+)*\s+"
    r"|sudo(?:\s+(?:-u\s+[^-\s]\S*|-\S+))*\s+"
    r"|nice(?:\s+(?:-n\s+[^-\s]\S*|-\S+))*\s+"
    r"|env(?:\s+(?:-u\s+[^-\s=][^\s=]*(?=\s)|-\S+|\w+=\S+))*\s+"
    r"|timeout(?:\s+-\S+)*\s+\d+(?:\.\d+)?[smhd]?\s+"
    r"|xargs(?:\s+(?:-P\s+\d+|-\S+))*\s+)*"
)
RUNNER_PREFIX = (
    r"(?:(?:uvx|npx|yarn)\s+|(?:uv|poetry|pdm|hatch)\s+run\s+"
    r"|pnpm\s+exec\s+|python3?\s+-m\s+)*"
    r"(?:/(?:[\w.-]+/)+)?"
)
PYTEST_VERB_RE = COMMAND_HEAD + RUNNER_PREFIX + r"pytest(?![\w-])"
PYTEST_VERB_FINDER = re.compile(PYTEST_VERB_RE)


@lru_cache(maxsize=1)
def _shell_tokens() -> ModuleType | None:
    try:
        from hooks.scripts.managed_repo import teatree_src_on_path

        with teatree_src_on_path():
            from teatree.hooks import shell_tokens
    except (ImportError, SyntaxError):
        sys.stderr.write("orchestrator boundary gate: shell lexer unavailable; command is unreadable.\n")
        return None
    return shell_tokens


_PAST_CAP_RE = re.compile(r"""\$\(|[`'"]""")
_MAX_NESTING = 8
_EXECUTED_FILE_RE = re.compile(
    r"(?:^|[;&|\n])[^\S\n]*(?:(?:/(?:[\w.-]+/)+)?(?:bash|sh)(?:\s+-\S+)*\s+|source\s+|\.\s+|(?=\./))"
    r"(\.?/?[^\s<>|;&]+)"
)


def _heredoc_executes_body(document: "DocumentCommand", executed_files: dict[str, int]) -> bool:
    if document.piped_to or document.output_substitution or document.consumer[:1] not in {("cat",), ("tee",)}:
        return True
    target = document.target
    if not target and document.consumer[0] == "tee":
        target = next((arg for arg in document.consumer[1:] if not arg.startswith("-")), "")
    return not target or executed_files.get(target.removeprefix("./"), -1) > document.segment_start


_PYTEST_TARGETED_RE = re.compile(r"(?:^|\s)(?:-k|--deselect)(?:[=\s]|$)|::|(?:^|\s)\S*\.py(?:::|\s|$)")


def pytest_command_is_targeted(command: str) -> bool:
    matches = list(PYTEST_VERB_FINDER.finditer(command))
    if not matches:
        return False
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(command)
        segment = command[match.end() : end]
        boundary = re.search(r"[;&|\n(){}]", segment)
        if boundary is not None:
            segment = segment[: boundary.start()]
        if not _PYTEST_TARGETED_RE.search(segment):
            return False
    return True


def command_matches_non_pytest_heavy(command: str, heavy_pattern: re.Pattern[str]) -> bool:
    return bool(heavy_pattern.search(PYTEST_VERB_FINDER.sub(" __pytest__ ", command)))


_HELP_OR_VERSION_RE = re.compile(r"(?:^|\s)(?:--help|-h|--version)(?=\s|$)")
_NEVER_HELP_EXEMPT_RE = re.compile(r"\bfind\s+\S+.*-exec\b|\bls\s+-[a-zA-Z]*R[a-zA-Z]*\b")


def heavy_command_is_help_only(command: str, heavy_pattern: re.Pattern[str]) -> bool:
    saw_heavy = False
    for segment in re.split(r"[;&|\n(){}]", command):
        if heavy_pattern.search(segment):
            saw_heavy = True
            if _NEVER_HELP_EXEMPT_RE.search(segment) or not _HELP_OR_VERSION_RE.search(segment):
                return False
    return saw_heavy


_QUOTED_PYTEST_SELECTOR_RE = re.compile(r"[^\s;&|(){}]*\.py(?:::[^\s;&|(){}]+)?")
_SHELL_WORDS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})


def _quoted_shell_payload(words: list[str], basenames: set[str]) -> bool:
    if not words:
        return False
    if words[0] in {"eval", "ssh"}:
        return True
    if words[-1] == "<<<" and basenames & _SHELL_WORDS:
        return True
    command_option = words[-2] if words[-1] == "--" and len(words) > 1 else words[-1]
    return bool(re.fullmatch(r"-[a-z]*c", command_option) and (basenames & _SHELL_WORDS or "su" in basenames))


_QUOTED_VERB_RE = re.compile(r"\b(?:make|tox|webpack)\b")
_QUOTED_SEPARATOR_RE = re.compile(r"[;&|\n(){}]")


def _word_text(lexer: ModuleType, tokens: list["Token"], depth: int) -> list[str]:
    result: list[str] = []
    words: list[str] = []
    basenames: set[str] = set()
    after_pytest = False
    for index, token in enumerate(tokens):
        if token.kind is lexer.TokenKind.OP:
            result.append(token.value)
            words.clear()
            basenames.clear()
            after_pytest = False
            continue
        raw = token.raw or token.value
        pipe_to_shell = (
            len(tokens) > index + 2
            and words[:1] == ["echo"]
            and tokens[index + 1].value == "|"
            and tokens[index + 2].value.rsplit("/", 1)[-1] in _SHELL_WORDS
        )
        executes = _quoted_shell_payload(words, basenames) or pipe_to_shell
        for script in token.substitutions:
            result.extend(("\n", _scan_command(lexer, script, depth + 1, captured=not executes), "\n"))
        if executes:
            result.extend(("\n", _scan_command(lexer, token.value, depth + 1), "\n"))
        elif ("'" not in raw and '"' not in raw) or (
            after_pytest and _QUOTED_PYTEST_SELECTOR_RE.fullmatch(token.value)
        ):
            result.append(token.value)
        else:
            result.append(_QUOTED_SEPARATOR_RE.sub(" ", _QUOTED_VERB_RE.sub(" ", token.value)))
        result.append(" ")
        words.append(token.value)
        basenames.add(token.value.rsplit("/", 1)[-1])
        after_pytest = after_pytest or token.value == "pytest"
    return result


def _heredoc_text(
    lexer: ModuleType, documents: list["DocumentCommand"], command: str, depth: int, *, captured: bool
) -> list[str]:
    result: list[str] = []
    if not documents:
        return result
    executed_files = {
        match.group(1).removeprefix("./"): match.start(1) for match in _EXECUTED_FILE_RE.finditer(command)
    }
    for document in documents:
        body = document.body
        text_only = (
            captured
            and document.consumer[:1] == ("cat",)
            and not document.piped_to
            and not document.output_substitution
        )
        if not text_only and _heredoc_executes_body(document, executed_files):
            executable_text = body.body
            if body.terminated and not any("python" in word for stage in document.reachable_commands for word in stage):
                executable_text = _scan_command(lexer, body.body, depth + 1)
            result.extend(("\n", executable_text, "\n"))
        else:
            for script in body.substitutions:
                result.extend(("\n", _scan_command(lexer, script, depth + 1), "\n"))
    return result


def _scan_command(lexer: ModuleType, command: str, depth: int, *, captured: bool = False) -> str:
    if depth > _MAX_NESTING:
        return _PAST_CAP_RE.sub("\n", command)
    shell = lexer.read_shell(command, preserve_substitution=False)
    return "".join(
        [
            *_word_text(lexer, shell.hook_tokens(omit_documents=True), depth),
            *_heredoc_text(lexer, shell.document_commands(), command, depth, captured=captured),
        ]
    )


@lru_cache(maxsize=4)
def heavy_command_text(command: str) -> str | None:
    lexer = _shell_tokens()
    if lexer is None:
        return None
    try:
        return _scan_command(lexer, command, 0)
    except lexer.ShellWordError:
        return None
