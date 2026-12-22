"""Which credential-touching commands are a plain local read, served under the admins' standing rule at once.

Default-deny: every simple command must be a read-only program with only the options it is known to read with
(:mod:`teatree.agents.coordinator_reader_flags`), joined by pipes or sequencing only. An input redirect reads; an
output redirect, a device path, a background job, a subshell, a wrapper or any other program makes it not a plain
read, and the call then answers only to the admins' listed dangers.
"""

import re
from collections.abc import Callable, Mapping, Sequence

from teatree.agents.coordinator_commands import program_name
from teatree.agents.coordinator_limit_rules import prints_the_environment
from teatree.agents.coordinator_reader_flags import GIT_READ_FLAGS, operands, operands_of
from teatree.hooks._shell_lexer import ShellWordError, TokenKind, tokenize

_JOINS = frozenset({"|", "&&", "||", ";", "\n"})
_CHANGE_DIRECTORY = "cd"
_INPUT = "<"
_DEVICE = "/dev/"
#: find's tests and options; an action that runs a program or writes a file is not among them.
_FIND_VALUED = frozenset(
    {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-type", "-maxdepth", "-mindepth", "-size"}
    | {"-mtime", "-mmin", "-atime", "-amin", "-newer", "-perm", "-user", "-group", "-regex", "-iregex", "-links"}
)
_FIND_SWITCHES = frozenset(
    {"-print", "-print0", "-L", "-H", "-P", "-not", "!", "-a", "-o", "-and", "-or", "-empty", "-true", "-false"}
    | {"-xdev", "-mount", "-follow", "-depth", "-prune", "-readable"}
)
_FORGE_CLI_READS = frozenset({("auth", "token"), ("auth", "status")})
_SQLITE_FORMATS = frozenset(
    {"-readonly", "-header", "-noheader", "-csv", "-json", "-line", "-list", "-column", "-box", "-markdown", "-table"}
)
_PSQL_FORMATS = frozenset(
    {"-A", "-t", "-q", "-X", "-At", "-tA", "--no-align", "--tuples-only", "--csv", "--quiet", "--no-psqlrc"}
)
_PSQL_COMMAND = ("-c", "--command")
#: What sqlite3 and psql read as a command of their own: a line that opens with a dot, a backslash anywhere.
_CLIENT_COMMAND = re.compile(r"[\r\n]\s*\.|\\")
_SELECT = re.compile(r"\s*select\b", re.IGNORECASE)
_SQLITE_WRITES = re.compile(r"\b(writefile|load_extension|edit)\s*\(", re.IGNORECASE)
_PSQL_WRITES = re.compile(
    r"\binto\b|\bfor\s+(?:no\s+key\s+)?(?:update|share)\b"
    r"|\b(?:nextval|setval|set_config|lo_\w+|pg_(?:read|ls|stat|file|terminate|cancel|reload|sleep|advisory)\w*|dblink\w*)\s*\(",
    re.IGNORECASE,
)


def _simple_commands(command: str) -> list[list[str]] | None:
    try:
        tokens = tokenize(command, punctuation=True)
    except ShellWordError:
        return None
    found: list[list[str]] = [[]]
    for token in tokens:
        if token.kind is TokenKind.OP and token.value in _JOINS:
            found.append([])
        elif token.kind is TokenKind.OP and token.value == _INPUT:
            continue
        elif token.kind is TokenKind.OP or token.substitutions or token.value.startswith(_DEVICE):
            return None
        else:
            found[-1].append(token.value)
    return [argv for argv in found if argv]


def _sql_reads(sql: str, writes: re.Pattern[str]) -> bool:
    """Whether *sql* is one plain statement: a SELECT, or ``.dump`` alone. A client command on any line is none."""
    statement = sql.strip().removesuffix(";")
    if statement == ".dump":
        return True
    plain = ";" not in statement and not _CLIENT_COMMAND.search(statement)
    return plain and bool(_SELECT.match(statement)) and not writes.search(statement)


def _psql_reads(args: Sequence[str]) -> bool:
    """``psql <connection> -c "SELECT …"`` with output-format flags only: the one psql shape that only reads."""
    statements: list[str] = []
    expecting_sql = False
    for arg in args:
        if expecting_sql:
            statements.append(arg)
            expecting_sql = False
        elif arg in _PSQL_COMMAND:
            expecting_sql = True
        elif arg.startswith("--command="):
            statements.append(arg.partition("=")[2])
        elif arg.startswith("-") and arg not in _PSQL_FORMATS:
            return False
    return not expecting_sql and len(statements) == 1 and _sql_reads(statements[0], _PSQL_WRITES)


def _sqlite_reads(args: Sequence[str]) -> bool:
    options = {arg for arg in args if arg.startswith("-")}
    database_and_sql = [arg for arg in args if not arg.startswith("-")]
    sql = database_and_sql[1:]
    return options <= _SQLITE_FORMATS and len(sql) == 1 and _sql_reads(sql[0], _SQLITE_WRITES)


def _find_reads(args: Sequence[str]) -> bool:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in _FIND_VALUED:
            index += 2
        elif arg in _FIND_SWITCHES or not arg.startswith("-"):
            index += 1
        else:
            return False
    return True


def _forge_cli_reads(args: Sequence[str]) -> bool:
    return tuple(args[:2]) in _FORGE_CLI_READS


def _pass_reads(args: Sequence[str]) -> bool:
    return tuple(args[:1]) == ("show",)


_READ_CHECKS: Mapping[str, Callable[[Sequence[str]], bool]] = {
    "find": _find_reads,
    "gh": _forge_cli_reads,
    "glab": _forge_cli_reads,
    "pass": _pass_reads,
    "sqlite3": _sqlite_reads,
    "psql": _psql_reads,
}


def _git_credential_reads(program: str, args: Sequence[str]) -> bool:
    """``git credential fill`` and a helper's ``get`` print a stored login; the other actions change it."""
    helper = program.removeprefix("git-") if program.startswith("git-credential-") else ""
    if program == "git" and args[:1] and args[0].startswith("credential-"):
        helper, args = args[0], args[1:]
    if helper:
        return tuple(args[:1]) == ("get",)
    return program == "git" and tuple(args[:2]) == ("credential", "fill")


def _reads(argv: Sequence[str]) -> bool:
    program, args = program_name(argv[0]), tuple(argv[1:])
    if prints_the_environment(tuple(argv)) or _git_credential_reads(program, args):
        return True
    check = _READ_CHECKS.get(program)
    return check(args) if check is not None else operands(program, args) is not None


def is_credential_read(command: str) -> bool:
    simple = _simple_commands(command)
    return bool(simple) and all(map(_reads, simple or ()))


def _git_writes_nothing(argv: Sequence[str]) -> bool:
    """A git subcommand that only reads, with only its known options; ``-C <dir>`` alone may come before it."""
    rest = list(argv[1:])
    while len(rest) > 1 and rest[0] == "-C":
        rest = rest[2:]
    spec = GIT_READ_FLAGS.get(rest[0]) if rest else None
    return spec is not None and operands_of(spec, rest[1:]) is not None


def part_writes_nothing(argv: Sequence[str]) -> bool:
    """Whether one simple command changes no file: a plain read, a git read of a repository, or a ``cd``."""
    program = program_name(argv[0])
    return program == _CHANGE_DIRECTORY or _reads(argv) or (program == "git" and _git_writes_nothing(argv))


def writes_nothing(command: str) -> bool:
    """Whether every part of *command* changes no file."""
    simple = _simple_commands(command)
    return bool(simple) and all(part_writes_nothing(argv) for argv in simple or ())
