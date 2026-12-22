"""Which failing testing-result entries may reach the reviewer instead of blocking the ticket.

Only a failing unit-test run that names its command is carried: ``pytest`` (also through ``uv run`` or
``python -m``), ``nx test``, ``ng test``, ``jest``, ``vitest`` and ``npm test``, each also behind ``xargs``
(the changed test files of a large diff arrive as one list). Everything else blocks:
E2E in any spelling, any build (the frontend production build included), lint, type checks and any
command not on that list.
"""

import re
from typing import Final

from teatree.hooks._shell_lexer import ShellWordError, TokenKind, tokenize

TESTING_FINDINGS_KEY: Final[str] = "testing_findings"
DEFERRED_SPECS_KEY: Final[str] = "e2e_deferred_specs"
NOT_RUNNABLE_KIND: Final[str] = "capability_missing"
FINDINGS_HEADER: Final[str] = (
    "TESTING FINDINGS: the testing run recorded these failures and a green `t3 tool verify-gates` "
    "receipt at the tested head let the ticket advance. Judge each one; hold if it is a real defect:"
)
_MAX_FINDING: Final[int] = 300
_E2E_MARKERS: Final[re.Pattern[str]] = re.compile(r"e2e|playwright|cypress|test:ui|t3 browser", re.IGNORECASE)
_NON_UNIT_MARKERS: Final[re.Pattern[str]] = re.compile(
    r"\b(?:build|lint|ruff|eslint|mypy|pyright|tsc|typecheck|type check|type-check)\b", re.IGNORECASE
)
_CHAIN_OPERATORS: Final[frozenset[str]] = frozenset({"&&", "||", ";", "|", "\n"})
_OUTPUT_FILTERS: Final[frozenset[str]] = frozenset({"head", "tail", "tee", "grep"})
_PACKAGE_RUNNERS: Final[frozenset[str]] = frozenset({"npx"})
_UV_RUN_VALUE_FLAGS: Final[frozenset[str]] = frozenset(
    {
        "--directory",
        "--project",
        "--package",
        "--python",
        "-p",
        "--with",
        "--with-requirements",
        "--group",
        "--extra",
        "--env-file",
        "--index",
    }
)
_XARGS_VALUE_FLAGS: Final[frozenset[str]] = frozenset(
    {
        "-a",
        "--arg-file",
        "-d",
        "--delimiter",
        "-E",
        "-I",
        "-L",
        "-n",
        "--max-args",
        "-P",
        "--max-procs",
        "-s",
        "--max-chars",
    }
)
_WRAPPERS: Final[dict[str, tuple[list[str], frozenset[str]]]] = {
    "uv": (["run"], _UV_RUN_VALUE_FLAGS),
    "xargs": ([], _XARGS_VALUE_FLAGS),
}
_ENV_ASSIGNMENT: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_STREAM_MERGE: Final[re.Pattern[str]] = re.compile(r"\d*>&\d+")


def carriable_failure(run: object) -> bool:
    """True iff *run* is a failing unit-test entry that names its command and nothing marks it E2E or non-unit."""
    if not isinstance(run, dict):
        return False
    command = str(run.get("command") or "").strip()
    if not command or not is_unit_test_command(command):
        return False
    described = " ".join(str(run.get(field) or "") for field in ("name", "command", "error", "reason"))
    named = " ".join(str(run.get(field) or "") for field in ("name", "command"))
    return not _E2E_MARKERS.search(described) and not _NON_UNIT_MARKERS.search(named)


def deferrable_to_e2e(run: object) -> bool:
    """True iff *run* is a browser spec the testing slot recorded as not runnable (``capability_missing``)."""
    if not isinstance(run, dict) or run.get("passed") is not False or run.get("failure_kind") != NOT_RUNNABLE_KIND:
        return False
    return bool(_E2E_MARKERS.search(" ".join(str(run.get(field) or "") for field in ("name", "command"))))


def is_unit_test_command(command: str) -> bool:
    """True iff every program *command* chains is a unit-test runner, a ``cd`` or an output filter after a pipe."""
    try:
        tokens = tokenize(command)
    except ShellWordError:
        return False
    segments: list[list[str]] = [[]]
    operators: list[str] = []
    for token in tokens:
        if token.kind is TokenKind.OP:
            if token.value not in _CHAIN_OPERATORS:
                return False
            if token.value == "\n" and not segments[-1]:
                continue
            segments.append([])
            operators.append(token.value)
        elif not _STREAM_MERGE.fullmatch(token.raw):
            segments[-1].append(token.value)
    if operators[-1:] == ["\n"] and not segments[-1]:
        segments.pop()
    return _runs_only_unit_commands(segments, operators)


def _runs_only_unit_commands(segments: list[list[str]], operators: list[str]) -> bool:
    ran_a_runner = False
    for index, segment in enumerate(segments):
        argv = _without_env_assignments(segment)
        piped = index > 0 and operators[index - 1] == "|"
        if not argv:
            return False
        if argv[0] == "cd" and not piped:
            continue
        if piped and argv[0] in _OUTPUT_FILTERS:
            continue
        if not _unit_runner(argv):
            return False
        ran_a_runner = True
    return ran_a_runner


def _without_env_assignments(argv: list[str]) -> list[str]:
    cursor = 0
    while cursor < len(argv) and _ENV_ASSIGNMENT.match(argv[cursor]):
        cursor += 1
    return argv[cursor:]


def _unit_runner(argv: list[str]) -> bool:
    if argv[0] in _PACKAGE_RUNNERS:
        argv = argv[1:]
    if not argv:
        return False
    program, rest = argv[0], argv[1:]
    if program in _WRAPPERS:
        return _wrapped_runner(rest, *_WRAPPERS[program])
    if program in {"python", "python3"}:
        return rest[:2] == ["-m", "pytest"]
    if program in {"nx", "ng"}:
        return rest[:1] == ["test"]
    if program == "npm":
        return rest[:1] == ["test"] or rest[:2] == ["run", "test"]
    return program in {"pytest", "jest", "vitest"}


def _wrapped_runner(args: list[str], lead: list[str], value_flags: frozenset[str]) -> bool:
    if args[: len(lead)] != lead:
        return False
    cursor = len(lead)
    while cursor < len(args) and args[cursor].startswith("-"):
        cursor += 2 if args[cursor] in value_flags else 1
    return _unit_runner(args[cursor:]) if cursor < len(args) else False


def describe_finding(run: object) -> str:
    """One line for a carried failure: its name, its command and its recorded error."""
    if not isinstance(run, dict):
        return str(run)[:_MAX_FINDING]
    name = str(run.get("name") or "unnamed run")
    command = str(run.get("command") or "").strip()
    detail = str(run.get("error") or run.get("reason") or "no verdict recorded")
    ran = f" (`{command}`)" if command else ""
    return f"{name}{ran}: {detail}"[:_MAX_FINDING]


def findings_text(findings: object) -> str:
    """The bulleted findings a reviewing brief shows, or '' when *findings* holds none."""
    entries = [entry for entry in findings if isinstance(entry, str) and entry] if isinstance(findings, list) else []
    return "\n".join(f"- {entry}" for entry in entries)
