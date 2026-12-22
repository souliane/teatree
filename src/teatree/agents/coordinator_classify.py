"""One verdict for a coordinator tool call: a limit it crosses, a thing it cannot resolve, or nothing.

The shell is default-deny. A command is read by a strict reader; one it cannot resolve is refused, and one
that resolves runs only when every simple command is on the allowlist with arguments that pass, every path
checked against the protected places. The rules that name the owner's four limits stay in front, so a refusal
that crosses one says which. That default-deny reader is the read-only run's; an admin's run answers only to the deny
list of :func:`classify_admin_call`. A malformed input or an exception inside the hook denies a read-only run.
"""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from teatree.agents.command_walk import UNREAD_PREFIX, Part, directories
from teatree.agents.coordinator_allowlist import denied_reason, program_of
from teatree.agents.coordinator_capabilities import (
    CREDENTIAL_CHANGE,
    CREDENTIAL_USE,
    DANGEROUS_TOOLS,
    DENY_LIST_ACTION,
    DISCARD,
    SAFETY_HOOK_CHANGE,
    Danger,
)
from teatree.agents.coordinator_commands import strict_commands
from teatree.agents.coordinator_credential_reads import part_writes_nothing, writes_nothing
from teatree.agents.coordinator_limit_rules import (
    LimitVocabulary,
    crossed_by_command,
    limits_crossed,
    silences_scanning,
)
from teatree.agents.coordinator_path_rules import PATH_TOOLS, ProtectedPaths, paths_of, tool_walk_reason
from teatree.agents.coordinator_shell import PATH_PIECE, Simple, Unresolvable, cd_target, read_simple_commands
from teatree.agents.coordinator_tool_limits import crossed_by_tool
from teatree.agents.credential_verdict import credential_danger, credential_verdict
from teatree.agents.own_files import BoxCredentialPlaces, kept_in_place
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.phase_tools import PEER_WRITES
from teatree.hooks._shell_lexer import unreadable_reason
from teatree.utils.credential_scrub import carries_token_literal

ALTERNATIVES = (
    "Use an allowlisted command: ls, cat, grep, git status|log|diff, gh pr view, docker ps, or a "
    "`t3 <overlay> live` command. Anything else needs an admin to ask for it: say so in your answer."
)


@dataclass(frozen=True, slots=True)
class Crossing:
    """Why a call is refused: the owner's limit it crosses, or ``None`` and the reason it cannot be allowed."""

    limit: AdminDecision | None
    why: str = ""
    danger: Danger | None = None
    key: str = ""


_MALFORMED = Crossing(None, "its input is malformed")
#: The key every refusal of a command an admin's run could not read carries, whatever it says why.
UNREADABLE_KEY = "unreadable"
_PLAIN_FORM = "issue it again in a simple, plain form"
UNREADABLE_ON_AN_ADMINS_RUN = Crossing(
    None, f"the command could not be read; {_PLAIN_FORM} (no variables, substitutions or eval)", key=UNREADABLE_KEY
)


def unreadable_on_an_admins_run(why: str) -> Crossing:
    return Crossing(None, f"the command could not be read: {why}; {_PLAIN_FORM}", key=UNREADABLE_KEY)


def default_deny(command: str, protected: ProtectedPaths) -> str | None:
    """Why *command* may not run, else ``None``: it must be fully resolvable and every command allowlisted."""
    parsed = read_simple_commands(command)
    if isinstance(parsed, Unresolvable):
        return parsed.why
    for part in directories(parsed, (protected.workdir,), protected):
        target = cd_target(part.argv) if program_of(part.argv[0]) == "cd" else None
        lost = target.why if isinstance(target, Unresolvable) else part.unplaced
        if reason := lost or denied_reason(part.argv, protected.checker(part.bases[-1])):
            return reason
    return None


def classify_command(
    command: str, vocabulary: LimitVocabulary, protected: ProtectedPaths | None = None
) -> Crossing | None:
    limit = crossed_by_command(command, vocabulary)
    if limit is not None:
        return Crossing(limit)
    reason = default_deny(command, protected or ProtectedPaths.from_environment())
    return Crossing(None, reason) if reason else None


_READ_TOOLS = frozenset({"Read", "Grep", "Glob", "NotebookRead"})
_MCP_PREFIX = "mcp__"


_NOT_AN_ADMIN = "this run answers someone who is not an admin and"
_BRIDGED = Crossing(None, f"{_NOT_AN_ADMIN} runs no t3 command")
_WRITE_TOOL = Crossing(None, f"{_NOT_AN_ADMIN} calls no write tool")
_READ_TOOLS_ONLY = Crossing(None, f"{_NOT_AN_ADMIN} is limited to read tools")


def _read_only_refusal(tool_name: str, tool_input: object) -> Crossing | None:
    if tool_name == "Bash":
        command = str(tool_input.get("command")) if isinstance(tool_input, Mapping) else ""
        parsed = read_simple_commands(command, allow_redirects=False)
        if isinstance(parsed, Unresolvable):
            return Crossing(None, parsed.why)
        return _BRIDGED if any(program_of(argv[0]) == "t3" for argv in parsed) else None
    if tool_name.startswith(_MCP_PREFIX):
        name = tool_name.rsplit("__", 1)[-1]
        writes = name in PEER_WRITES or crossed_by_tool(name) is not None
        return _WRITE_TOOL if writes else None
    return None if tool_name in _READ_TOOLS else _READ_TOOLS_ONLY


def classify_read_only_call(
    tool_name: str, tool_input: object, vocabulary: LimitVocabulary, protected: ProtectedPaths | None = None
) -> Crossing | None:
    """The refusal for a run that answers someone who is not an admin: read tools and the read-only shell only.

    No write, edit, merge, ``t3`` command (each is bridged to the worker) or MCP write tool is allowed; the ordinary
    refusals still apply, and the server withholds every write tool it mounts.
    """
    return _read_only_refusal(tool_name, tool_input) or classify_tool_call(tool_name, tool_input, vocabulary, protected)


def classify_tool_call(
    tool_name: str, tool_input: object, vocabulary: LimitVocabulary, protected: ProtectedPaths | None = None
) -> Crossing | None:
    """The refusal for one tool call, else ``None``; never raises on a shape it does not expect."""
    places = protected or ProtectedPaths.from_environment()
    if tool_name == "Bash":
        command = tool_input.get("command") if isinstance(tool_input, Mapping) else None
        if not isinstance(command, str) or not command.strip():
            return _MALFORMED
        return classify_command(command, vocabulary, places)
    if tool_name in PATH_TOOLS:
        paths = paths_of(tool_name, tool_input) if isinstance(tool_input, Mapping) else None
        if paths is None or not isinstance(tool_input, Mapping):
            return _MALFORMED
        if any(places.reason(path) for path in paths):
            return Crossing(AdminDecision.CREDENTIALS)
        walk = tool_walk_reason(tool_name, tool_input, places)
        return Crossing(None, walk) if walk else None
    limit = crossed_by_tool(tool_name)
    return Crossing(limit) if limit is not None else None


DenyLine = Callable[[str, Mapping[str, object], str], str | None]
#: Lane B's argument names, per tool, mapped to the names the classifier and the deny list read.
LANE_B_ARGUMENTS: Mapping[str, Mapping[str, str]] = {
    "Read": {"path": "file_path", "offset": "offset", "limit": "limit"},
    "Write": {"path": "file_path", "content": "content"},
    "Edit": {"path": "file_path", "old": "old_string", "new": "new_string"},
    "Grep": {"pattern": "pattern", "glob": "glob"},
    "Bash": {"command": "command"},
}


type ToolArguments = dict[str, object]


def classifier_arguments(tool_name: str, tool_input: Mapping[str, object]) -> ToolArguments:
    """*tool_input* of a Lane B tool under the names the classifier reads; any other tool's as it is."""
    names = LANE_B_ARGUMENTS.get(tool_name, {})
    return {names.get(key, key): value for key, value in tool_input.items()}


@dataclass(frozen=True, slots=True)
class CallSite:
    """Where one call is screened: the overlay's deny list, and the directory the run's shell is in."""

    deny_line: DenyLine | None = None
    cwd: str = ""


_NOWHERE = CallSite()


def classify_admin_call(
    tool_name: str,
    tool_input: object,
    vocabulary: LimitVocabulary,
    protected: ProtectedPaths | None = None,
    *,
    site: CallSite = _NOWHERE,
) -> Crossing | None:
    """The holds an admin's run answers to: only a call that matches one of the admins' exceptions.

    An overlay's deny list answers first and can only add holds: the core holds (a dangerous tool, a protected path,
    the credential rule) always stand, and the other core limit rules stand in for the overlay's list only when it
    keeps none. A check that raises is not caught here, so the screen refuses the call; a command the reader cannot
    resolve is refused too. A path a command names without a slash is read from the directory *site* says the run's
    shell is in.
    """
    given = tool_input if isinstance(tool_input, Mapping) else None
    line = site.deny_line(tool_name, given, site.cwd) if site.deny_line is not None and given is not None else None
    if line and given is not None and not line.startswith(UNREAD_PREFIX):
        return _deny_listed(line, tool_name, given)
    crossing = _core_crossing(tool_name, tool_input, vocabulary if line is None else None, protected, site)
    if not line or (crossing is not None and crossing.danger is not None and not crossing.danger.card):
        return crossing
    return unreadable_on_an_admins_run(line.removeprefix(UNREAD_PREFIX))


def _core_crossing(
    tool_name: str,
    tool_input: object,
    vocabulary: LimitVocabulary | None,
    protected: ProtectedPaths | None,
    site: CallSite,
) -> Crossing | None:
    places = protected or ProtectedPaths.from_environment()
    if tool_name == "Bash":
        command = tool_input.get("command") if isinstance(tool_input, Mapping) else None
        if not isinstance(command, str):
            return UNREADABLE_ON_AN_ADMINS_RUN
        if reason := unreadable_reason(command):
            return unreadable_on_an_admins_run(reason)
        start = tuple(dict.fromkeys((places.workdir, *((Path(site.cwd),) if site.cwd else ()))))
        return _command_danger(command, vocabulary, places, start)
    if tool_name in PATH_TOOLS:
        return _path_tool_danger(tool_name, tool_input, places)
    name = tool_name.rsplit("__", 1)[-1]
    danger = DANGEROUS_TOOLS.get(name)
    return Crossing(None, f"it could mean {danger.exception}", danger=danger, key=name) if danger is not None else None


def classify_agent_call(tool_name: str, tool_input: object, *, site: CallSite) -> Crossing | None:
    """A call on a run that is not a coordinator's: its deny list, then the core credential rule; the worst wins.

    A deny-list stop answers first; a credential stop outranks a hold of the deny list, which answers before any card.

    The rule reads the box's credential places only: a source file named after a token or a secret, and a file the
    run's repository tracks (an ``.env.qa``, an ``.npmrc``), are the work's own; writing a credential value is not.
    """
    given = tool_input if isinstance(tool_input, Mapping) else {}
    if (
        tool_name == "Bash"
        and isinstance(command := given.get("command"), str)
        and (reason := unreadable_reason(command))
    ):
        return _deny_listed(f"{UNREAD_PREFIX}{reason}", tool_name, given)
    line = site.deny_line(tool_name, given, site.cwd) if site.deny_line is not None else None
    if line and not line.startswith(UNREAD_PREFIX):
        return _deny_listed(line, tool_name, given)
    crossing = _credential_crossing(tool_name, given, site.cwd)
    stopped = crossing is not None and crossing.danger is not None and not crossing.danger.card
    return _deny_listed(line, tool_name, given) if line and not stopped else crossing


def _credential_crossing(tool_name: str, given: Mapping[str, object], cwd: str) -> Crossing | None:
    """The core credential rule's verdict on one call of a run that is not a coordinator's."""
    places = BoxCredentialPlaces(cwd)
    if tool_name == "Bash":
        command = given.get("command")
        if not isinstance(command, str):
            return None
        places = BoxCredentialPlaces(cwd, in_place=kept_in_place(command))
        value = carries_token_literal(command) and not writes_nothing(command)
        danger = credential_verdict(command, places) or (CREDENTIAL_CHANGE if value else None)
        return _danger(danger, command) if danger is not None else None
    paths = (paths_of(tool_name, given) or ()) if tool_name in PATH_TOOLS else ()
    if any(places.search(path) for path in paths):
        return _danger(_touch(tool_name), tool_name)
    value = tool_name not in _READ_TOOLS and carries_token_literal(_written_text(given))
    return _danger(CREDENTIAL_CHANGE, tool_name) if value else None


def _written_text(given: Mapping[str, object]) -> str:
    edits = given.get("edits")
    news = (
        [str(edit.get("new_string", "")) for edit in edits if isinstance(edit, Mapping)]
        if isinstance(edits, list)
        else []
    )
    return "\n".join([str(given.get("content") or ""), str(given.get("new_string") or ""), *news])


def _touch(tool_name: str) -> Danger:
    return CREDENTIAL_USE if tool_name in _READ_TOOLS else CREDENTIAL_CHANGE


def _path_tool_danger(tool_name: str, tool_input: object, places: ProtectedPaths) -> Crossing | None:
    paths = (paths_of(tool_name, tool_input) if isinstance(tool_input, Mapping) else None) or ()
    if tool_name not in _READ_TOOLS and any(places.is_safety_hook(path) for path in paths):
        return _danger(SAFETY_HOOK_CHANGE, tool_name)
    return _danger(_touch(tool_name), tool_name) if any(places.reason(path) for path in paths) else None


def _deny_listed(line: str, tool_name: str, tool_input: Mapping[str, object]) -> Crossing:
    call = json.dumps([tool_name, tool_input], sort_keys=True, default=str)
    danger = Danger(line.removeprefix("it would "), DENY_LIST_ACTION, card=False)
    return Crossing(None, line, danger=danger, key=f"deny:{hashlib.sha256(call.encode()).hexdigest()[:12]}")


def _command_danger(
    command: str, vocabulary: LimitVocabulary | None, places: ProtectedPaths, start: tuple[Path, ...]
) -> Crossing | None:
    """The worst verdict over every part of *command*: stopped, unreadable, a card, a credential use, else served.

    Each simple command, and each one a shell script, ``eval`` or ``find`` runs, is read with its quotes removed and
    checked from every directory a ``cd`` may have left it in, so no part hides behind another and no name behind its
    quoting. A command that cannot be read is refused: it is re-issued as plain simple commands. A credential read in
    place is served under the admins' rule; one sent out or changed, and a scanning hook changed, are stopped, read or
    not. With no *vocabulary* an overlay's deny list stands in for every core limit but the credential one.
    """
    parts = strict_commands(command)
    walk = [] if isinstance(parts, Unresolvable) else list(directories(parts, start, places))
    unread = parts.why if isinstance(parts, Unresolvable) else next((p.unplaced for p in walk if p.unplaced), "")
    if unread:
        return _unread_danger(command, places, unread)
    if silences_scanning(command) or any(_changes_a_safety_hook(part.argv, part.bases, places) for part in walk):
        return _danger(SAFETY_HOOK_CHANGE, command)
    limits = set(limits_crossed(command, vocabulary or LimitVocabulary()))
    if vocabulary is None:
        limits &= {AdminDecision.CREDENTIALS}
    if _names_a_protected_place(command, walk, places):
        limits.add(AdminDecision.CREDENTIALS)
    credential = credential_danger(command) if AdminDecision.CREDENTIALS in limits else None
    if credential is not None and not credential.card:
        return _danger(credential, command)
    if AdminDecision.IRREVERSIBLE in limits:
        return _danger(DISCARD, command)
    return _danger(credential, command) if credential is not None else None


def _unread_danger(command: str, places: ProtectedPaths, why: str) -> Crossing:
    """A command read only as text: stopped for a scanning hook or a credential it names, else returned unreadable."""
    hook = not writes_nothing(command) and any(places.is_safety_hook(w) for w in _slashed(command))
    if hook or silences_scanning(command):
        return _danger(SAFETY_HOOK_CHANGE, command)
    named = any(places.reason(word) for word in _slashed(command))
    credential = credential_danger(command) if named else credential_verdict(command)
    stopped = credential is not None and not credential.card
    return _danger(credential, command) if stopped else unreadable_on_an_admins_run(why)


def _names_a_protected_place(command: str, walk: list[Part], places: ProtectedPaths) -> bool:
    """Whether a part, or a word its wrappers took off (``--env-file``), names a protected place from where it ran."""
    if any(places.reason(word, base) for part in walk for word in _path_words(part.argv) for base in part.bases):
        return True
    reached = tuple(dict.fromkeys(base for part in walk for base in part.bases))
    written = read_simple_commands(command)
    raw = set() if isinstance(written, Unresolvable) else {word for simple in written for word in _path_words(simple)}
    return any(places.reason(word, base) for word in raw for base in reached)


def _slashed(command: str) -> list[str]:
    return [word for word in PATH_PIECE.findall(command) if "/" in word]


def _path_words(argv: Simple) -> set[str]:
    """The pieces of *argv*'s words that may name a path: each piece of a word with no space, else a slashed one."""
    found: set[str] = set()
    for word in argv:
        spaced = any(char.isspace() for char in word)
        found.update(piece for piece in PATH_PIECE.findall(word) if not spaced or "/" in piece)
    return found


def _changes_a_safety_hook(argv: Simple, bases: tuple[Path, ...], places: ProtectedPaths) -> bool:
    return not part_writes_nothing(argv) and any(
        places.is_safety_hook(word, base) for word in _path_words(argv) for base in bases
    )


def _danger(danger: Danger, subject: str) -> Crossing:
    key = f"{danger.decision}:{hashlib.sha256(subject.encode()).hexdigest()[:12]}"
    return Crossing(danger.decision, f"it could mean {danger.exception}", danger=danger, key=key)
