"""The admin's deny list, the one home the overlay's ``deny_list_line`` asks; everything not certainly on it is allowed.

Five lines: a credential leaving the box, a force-push or delete of a default branch (or of any branch of a ruled
repository, the colleagues' rule), switching off secret scanning, writing to a production system, and deleting work that
may exist on no remote: a git directory, or files outside the run's work tree and temp folder, removed recursively.
Each is matched on every action a call holds, in every spelling the tools accept. Git's own discards are not on it.

The shell screen is a second line. In front of it, a run's pod mounts no Kubernetes secret and no service-account
token (``deploy/kubernetes/base/admission.yaml``); its environment carries no forge credential, though it does carry
the model key, the run's bridge grant and, for an e2e run, the test login (:mod:`teatree.agent_sandbox.env_scope`). The
network policy and the egress proxy's allowlist (``deploy/kubernetes/base/networkpolicies.yaml``,
``deploy/image/egress/squid.conf``) send its traffic through the proxy where the cluster enforces the policy, so a run
publishes its commits through ``t3 push``, bridged to the worker's publish job, which runs the pushed-commit scan and
the repository's pre-push hooks first (:mod:`teatree.agent_sandbox.push_gates`; an admin may waive the hooks, never
the scan).
"""

import json
import os
import re
from itertools import starmap
from pathlib import Path, PurePath
from urllib.parse import unquote

from teatree.agents.command_walk import UNREAD_PREFIX
from teatree.agents.coordinator_commands import commands, strict_commands
from teatree.agents.coordinator_path_rules import FILE_WRITE_TOOLS, paths_of
from teatree.agents.coordinator_shell import Unresolvable
from teatree.agents.git_places import hook_directories, in_git_directory, is_hook_place
from teatree.agents.heredoc_text import text_heredoc_call
from teatree.agents.own_files import is_tracked_file, kept_in_place
from teatree.forge_writer.rules.ruled import is_ruled_project
from teatree.hooks._shell_lexer import ShellWordError
from teatree.hooks.gate_bypass_detect import CONFIG_GROUPS, SETTING_WRITE_TOOL, settings_write_deny_reason
from teatree.hooks.git_bypass_detect import HOOK_SILENCING_REASONS, git_bypass_deny_reason
from teatree.hooks.scanning_off import HOOK_PROGRAMS, SCANNING_CONFIG, switches_scanning_off
from teatree.hooks.secret_file_print_detect import names_a_secret_file, secret_print_deny_reason
from teatree.seam_default.repos import declared_repos
from teatree.session_guard.command_inventory import ActionKind
from teatree.session_guard.git_commands import GitInvocation
from teatree.session_guard.session_actions import WEB_TOOLS, ForgeArgs, GatedAction, Ownership, ToolInput, gated_actions
from teatree.session_guard.shell_argv import Argv
from teatree.session_guard.shell_changes import SCANNER, Crossed, removes_the_scanner, shell_verdict
from teatree.utils.credential_scrub import carries_token_literal
from teatree.utils.default_branches import PROTECTED_BRANCHES
from teatree.utils.git_branch import current_branch
from teatree.utils.git_containment.argv import is_git, verb_index
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.git_run import run
from teatree.utils.git_status import current_branch_strict
from teatree.utils.run import CommandFailedError

FILE_READ_TOOLS = frozenset({"Read", "NotebookRead"})
FORGE_PROGRAMS = frozenset({"glab", "gh"})
HTTP_PROGRAMS = frozenset({"curl", "wget"})
OUTBOUND_PROGRAMS = frozenset(
    {"curl", "wget", "nc", "ncat", "socat", "telnet", "scp", "sftp", "rsync", "ssh", "mail", "sendmail"}
)
METHOD_OPTIONS = ("-X", "--method", "--request")
BODY_OPTIONS = (
    "-f",
    "-F",
    "--field",
    "--raw-field",
    "-d",
    "--data",
    "--data-raw",
    "--data-binary",
    "--json",
    "--input",
)
WRITE_METHODS = frozenset({"PATCH", "POST", "PUT"})
BRANCH_ENDPOINT = re.compile(
    r"(?:api/v4/)?projects/(?P<project>[^/]+)/(?:repository/branches/(?P<gitlab>[^/]+)|protected_branches(?:/(?P<rule>[^/]+))?)"
    r"|repos/[^/]+/[^/]+/(?:git/refs/heads/(?P<ref>.+)|branches/(?P<protected>[^/]+)/protection.*)"
)
BRANCH_NAME_FIELD = re.compile(r"\bname=(?P<name>[^\s&]+)")
BRANCH_MUTATION = re.compile(r"\b(?:deleteRef|updateRef|branchRuleDelete)\b")
FORCED_FIELD = re.compile(r"\b(?:allow_)?force(?:_pushes|_push)?\"?\s*[:=]\s*\"?true\b", re.IGNORECASE)
SECRET_SETTING = re.compile(
    r"secret[_ -]?(?:scanning|detection|push[_ -]?protection)[^\n]{0,40}?\b(?:false|disabled|off)\b", re.IGNORECASE
)
SECRET_DETECTION_OFF = re.compile(r"\bSECRET_DETECTION_DISABLED\s*[= ]\s*(?:true|1)\b", re.IGNORECASE)
#: A secret name that marks a production credential: ``<SYSTEM>_PROD_<NAME>`` or ``<SYSTEM>_PRODUCTION_<NAME>``.
PRODUCTION_NAME = re.compile(r"\b[A-Z][A-Z0-9]*_PROD(?:UCTION)?_[A-Z0-9_]+")
OUTBOUND_CALL = re.compile(r"\b(?:curl|wget|requests\.|httpx\.|urllib|aiohttp|fetch\()|https?://", re.IGNORECASE)
_UPDATE_REF = "update-ref"
_HEADS = "refs/heads/"
_HEAD = "HEAD"
_REF_VALUE_OPTIONS = frozenset({"-m"})
_REFS_FROM_INPUT = "--stdin"

CREDENTIAL_OUT = "it would send a credential out of the box"
BRANCH_REMOVED = "it would force-push to or delete a default branch, or a branch of a colleagues' repository"
SCANNING_OFF = "it would switch off secret scanning or the git hooks that run it"
PRODUCTION_WRITE = "it would use a production credential"
WORK_DELETED = "it would delete work that may exist on no remote: a git directory, or files outside the work tree"
DENY_LIST = (CREDENTIAL_OUT, BRANCH_REMOVED, SCANNING_OFF, PRODUCTION_WRITE, WORK_DELETED)
_LINES = {Crossed.HOOKS: SCANNING_OFF, Crossed.WORK: WORK_DELETED, Crossed.CREDENTIAL: CREDENTIAL_OUT}


def fixed_refusal(tool_name: str, tool_input: ToolInput, cwd: str = "") -> str | None:
    try:
        return _refusal(tool_name, tool_input, cwd)
    except ShellWordError as exc:
        return f"{UNREAD_PREFIX}{exc or 'the command is incomplete'}"


def _refusal(tool_name: str, tool_input: ToolInput, cwd: str) -> str | None:
    if tool_name == "Bash":
        line = _command_refusal(str(tool_input.get("command", "")), cwd)
    elif tool_name in FILE_WRITE_TOOLS:
        line = _file_refusal(tool_name, tool_input, cwd)
    elif tool_name in FILE_READ_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        named = any(names_a_secret_file(spelling) for spelling in path_spellings(path, cwd))
        line = CREDENTIAL_OUT if named and not is_tracked_file(path, cwd) else None
    elif tool_name.startswith("mcp__") or tool_name in WEB_TOOLS:
        line = _tool_refusal(tool_name, tool_input)
    else:
        line = None
    if line and not line.startswith(UNREAD_PREFIX):
        return line
    ownership = Ownership(frozenset(), lambda directory: current_branch(directory) if directory else "", cwd)
    actions = gated_actions(tool_name, tool_input, ownership)
    return next((found for action in actions if (found := _action_refusal(action, cwd))), None) or line


def _action_refusal(action: GatedAction, cwd: str) -> str | None:
    if carries_token_literal(action.command):
        return CREDENTIAL_OUT
    slug, _, named = action.target.rpartition(":")
    unnamed = action.kind is ActionKind.UNNAMED_PUSH
    over_default = unnamed or action.target == "every branch" or not default_branch_names().isdisjoint(named.split(","))
    removed = action.removes_remote_work and (over_default or _pushes_to_ruled(slug, action.directory or cwd))
    return BRANCH_REMOVED if removed else None


def _pushes_to_ruled(slug: str, directory: str) -> bool:
    """A remote named by its name pushes where git would, read in the directory git targets; unreadable counts."""
    if not slug or "/" in slug:
        return _ruled(slug)
    url = run(repo=directory, args=["remote", "get-url", "--push", slug]) if directory else ""
    return not url or _ruled(slug_from_remote(url))


def path_spellings(path: str, cwd: str = "") -> tuple[str, ...]:
    """A path as written, normalised (``~``, doubled separators, ``.`` and ``..``) and with its links resolved."""
    if not path:
        return ()
    expanded = Path(path).expanduser()
    normal = re.sub(r"/+", "/", os.path.normpath(Path(cwd) / expanded if cwd else expanded))
    return tuple(dict.fromkeys((path, normal, str(Path(normal).resolve()))))


def _ruled(project: str) -> bool:
    """A colleagues' repository in any spelling; a numeric id has no offline path here, so it counts as one."""
    ref = unquote(project)
    return ref.isdigit() or is_ruled_project(ref)


def _command_refusal(command: str, cwd: str) -> str | None:
    """The worst line for *command*: any stop before a hold, so a part the screen holds never hides one it stops.

    A here-document that is only text is screened as its call, its body read only for the values it sets.
    """
    call = text_heredoc_call(command) or command
    if git_bypass_deny_reason(call) in HOOK_SILENCING_REASONS:
        return SCANNING_OFF
    verdict = shell_verdict(command, cwd)
    if verdict.crossed is not None:
        return _LINES[verdict.crossed]
    held = f"{UNREAD_PREFIX}{verdict.held}" if verdict.held else None
    return _text_refusal(command, call, cwd) or _moves_a_default_ref(call, cwd) or held


def _text_refusal(command: str, call: str, cwd: str) -> str | None:
    if secret_print_deny_reason(call) and not _reads_own_files(command, cwd):
        return CREDENTIAL_OUT
    if PRODUCTION_NAME.search(command):
        return PRODUCTION_WRITE
    if SECRET_DETECTION_OFF.search(command):
        return SCANNING_OFF
    programs = Argv.in_command(call)
    checks = (
        (SCANNING_OFF, _switches_scanning_off),
        (BRANCH_REMOVED, _removes_a_branch),
        (CREDENTIAL_OUT, _sends_a_credential),
    )
    return next((line for line, check in checks if any(check(program) for program in programs)), None)


def _reads_own_files(command: str, cwd: str) -> bool:
    """Whether *command* keeps in place and every secret-file word it names is a file the work tree tracks."""
    parts = strict_commands(command) if kept_in_place(command) else []
    words = [word for argv in ([] if isinstance(parts, Unresolvable) else parts) for word in argv[1:]]
    named = [word for word in words if names_a_secret_file(word)]
    return bool(named) and all(is_tracked_file(word, cwd) for word in named)


def _moves_a_default_ref(command: str, cwd: str) -> str | None:
    """A ``git update-ref`` that moves or deletes a default branch, or HEAD on one; one that reads its refs is held."""
    for argv in commands(command):
        index = verb_index(argv) if is_git(argv) else None
        if index is None or argv[index] != _UPDATE_REF:
            continue
        words = list(argv[index + 1 :])
        if _REFS_FROM_INPUT in words:
            return f"{UNREAD_PREFIX}it updates the refs its input names; name the ref in the call"
        operands = [word for at, word in enumerate(words) if not word.startswith("-") and words[at - 1 : at] != ["-m"]]
        ref = operands[0] if operands else ""
        on_default = False
        if ref == _HEAD and "--no-deref" not in words:
            try:
                on_default = current_branch_strict(cwd or ".") in default_branch_names()
            except CommandFailedError:
                return f"{UNREAD_PREFIX}the branch HEAD names could not be read; name the branch's ref in the call"
        if on_default or (ref.startswith(_HEADS) and ref.removeprefix(_HEADS) in default_branch_names()):
            return BRANCH_REMOVED
    return None


def _file_refusal(tool_name: str, tool_input: ToolInput, cwd: str) -> str | None:
    """A file tool never writes inside a git directory or a hooks directory git runs, nor empties the scan."""
    path = next(iter(paths_of(tool_name, tool_input) or []), "")
    spellings = path_spellings(path, cwd)
    hooks = hook_directories(_nearest_directories(spellings, cwd))
    text = str(tool_input.get("content") or tool_input.get("new_string") or json.dumps(tool_input.get("edits")))
    if any(in_git_directory(spelling) or is_hook_place(spelling, hooks) for spelling in spellings):
        return SCANNING_OFF
    if any(settings_write_deny_reason(spelling, text) for spelling in spellings):
        return SCANNING_OFF
    changes = _changes(tool_name, tool_input, path)
    written = "\n".join(new for _, new in changes)
    removes_scanner = any(starmap(removes_the_scanner, changes))
    if any(PurePath(spelling).name in SCANNING_CONFIG for spelling in spellings) and removes_scanner:
        return SCANNING_OFF
    if PRODUCTION_NAME.search(written) and OUTBOUND_CALL.search(written):
        return PRODUCTION_WRITE
    return None


def _nearest_directories(spellings: tuple[str, ...], cwd: str) -> tuple[Path, ...]:
    """The nearest existing directory above each spelling of a file, and the run's own: where git reads hooks from."""
    own = Path(cwd or ".")
    found = (next((above for above in Path(spelling).parents if above.is_dir()), own) for spelling in spellings)
    return tuple(dict.fromkeys((*found, own)))


def _changes(tool_name: str, tool_input: ToolInput, path: str) -> list[tuple[str, str]]:
    """The (before, after) text of each change a file tool makes."""
    if tool_name == "Write":
        try:
            before = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            before = ""
        return [(before, str(tool_input.get("content", "")))]
    edits = tool_input.get("edits") if tool_name == "MultiEdit" else [tool_input]
    return [
        (str(edit.get("old_string", "")), str(edit.get("new_string", "")))
        for edit in (edits if isinstance(edits, list) else [])
        if isinstance(edit, dict)
    ]


def _tool_refusal(tool_name: str, tool_input: ToolInput) -> str | None:
    payload = json.dumps(dict(tool_input), default=str)
    if tool_name.endswith(SETTING_WRITE_TOOL) and SECRET_SETTING.search(payload):
        return SCANNING_OFF
    if PRODUCTION_NAME.search(payload):
        return PRODUCTION_WRITE
    return CREDENTIAL_OUT if carries_token_literal(payload) else None


def _switches_scanning_off(program: Argv) -> bool:
    words = program.words(frozenset())
    names = {PurePath(word).name for word in words}
    joined = " ".join(program.tokens)
    git = GitInvocation.parse(program.tokens) if program.program == "git" else None
    if switches_scanning_off(program.tokens, program.prefix):
        return True
    if program.program in HOOK_PROGRAMS:
        return False
    if program.program in {"rm", "mv", "truncate", "unlink", "shred"} or (git and git.subcommand in {"rm", "mv"}):
        return bool(names & SCANNING_CONFIG)
    if program.program == "sed" and program.present("-i", "--in-place"):
        return bool(names & SCANNING_CONFIG) and SCANNER in joined.lower()
    return _weakens_forge_scanning(program, joined)


def _weakens_forge_scanning(program: Argv, joined: str) -> bool:
    if program.program == "t3":
        return bool(CONFIG_GROUPS & set(program.tokens)) and SECRET_SETTING.search(joined) is not None
    if program.program not in FORGE_PROGRAMS | HTTP_PROGRAMS:
        return False
    writes = bool(program.methods(*METHOD_OPTIONS) & WRITE_METHODS) or program.present(*BODY_OPTIONS)
    return writes and SECRET_SETTING.search(joined) is not None


def _removes_a_branch(program: Argv) -> bool:
    if program.program in FORGE_PROGRAMS:
        endpoints = [ForgeArgs.endpoint_of(program.words())]
    elif program.program in HTTP_PROGRAMS:
        endpoints = [ForgeArgs.endpoint_of(["api", token]) for token in program.tokens[1:] if "://" in token]
    else:
        return False
    methods = program.methods(*METHOD_OPTIONS)
    joined = " ".join(program.tokens)
    if BRANCH_MUTATION.search(joined):
        return True
    body_unseen = program.present("--input") or any(token.startswith("@") for token in program.tokens[1:])
    for endpoint in endpoints:
        found = BRANCH_ENDPOINT.fullmatch(endpoint.partition("?")[0])
        if found is None or not _guarded_branch(found, joined):
            continue
        if "DELETE" in methods or (methods & WRITE_METHODS and (FORCED_FIELD.search(joined) or body_unseen)):
            return True
    return False


def _guarded_branch(endpoint: re.Match[str], joined: str) -> bool:
    """A default branch, or any branch of a repository the colleagues' rules cover."""
    if endpoint["project"] and _ruled(endpoint["project"]):
        return True
    named = next((name for name in endpoint.group("gitlab", "rule", "ref", "protected") if name), "")
    branch = unquote(named) or ((field := BRANCH_NAME_FIELD.search(joined)) and field["name"]) or ""
    return branch in default_branch_names()


def default_branch_names() -> frozenset[str]:
    """The branch names guarded everywhere plus every declared repository's own trunk."""
    return PROTECTED_BRANCHES | frozenset(declared_repos().default_branches.values())


def _sends_a_credential(program: Argv) -> bool:
    senders = OUTBOUND_PROGRAMS | FORGE_PROGRAMS | {"t3"}
    return program.program in senders and carries_token_literal(" ".join(program.tokens))
