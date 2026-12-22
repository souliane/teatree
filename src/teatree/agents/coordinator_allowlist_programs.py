"""Argument rules for the allowlisted programs that have subcommands: git, gh, docker, t3, find, sed.

Each validator returns why the arguments are refused, else ``None``. They only ever allow a read: a verb that
could write, delete, run a program or reach a secret is simply not in the table, and a flag that could make an
allowed verb do one of those is refused by name.
"""

import re

from teatree.agents.agent_t3_forms import REQUIRED_FLAG, banned_flag_refusal
from teatree.agents.coordinator_limit_rules import ApiCall
from teatree.agents.coordinator_path_rules import PathChecker
from teatree.agents.shell_wrapper import FIND_RUNNERS, FIND_WRITERS

PathCheck = PathChecker
Args = tuple[str, ...]

_SED_SCRIPT = re.compile(r"^(\$|\d+)?(,(\$|\d+))?p$|^/[^/;{}]+/p$")
_FIND_REFUSED = FIND_RUNNERS | FIND_WRITERS
_FIND_LINKS = frozenset({"-L", "-follow", "-files0-from"})
_FIND_GLOBAL = re.compile(r"^-(H|P|O\d)$")
_API_SECRET = re.compile(r"(^|/)(keys|authorizations|secrets|tokens|hooks|deploy_keys|gpg_keys|access_tokens)(/|\?|$)")
_GH_READS = {
    "pr": frozenset({"view", "list", "checks", "diff", "status"}),
    "issue": frozenset({"view", "list", "status"}),
    "run": frozenset({"view", "list"}),
    "repo": frozenset({"view"}),
    "release": frozenset({"view", "list"}),
    "search": frozenset({"issues", "prs", "repos", "code", "commits"}),
}
_GH_API_READ_OPTIONS = frozenset(
    {"-X", "--method", "-q", "--jq", "-t", "--template", "--cache", "-i", "--include", "--paginate", "--slurp"}
    | {"--silent", "-h", "--help"}
)
_OVERLAY = re.compile(r"^[a-z][a-z0-9_-]*$")
#: group -> verbs: the live reads and controls, queueing and cancelling work, and the read verbs ("" = the group).
#: A verb that reconciles owner questions, posts, advances a marker, probes a provider or reads the session's own
#: files is not a read and is not here (`checking`, `health show`, `tokens` without `--cached`, `sessions`).
#: The live controls refuse a coordinating target themselves (`live_ingress`, `live resume`).
T3_SEAMS: dict[str, frozenset[str]] = {
    "live": frozenset({"list", "inspect", "steer", "follow-up", "pause", "resume"}),
    "db": frozenset({"query"}),
    "tasks": frozenset({"list", "create", "cancel"}),
    "ticket": frozenset({"list", "show", "list-clears", "dead-rows", "partial-merge-report"}),
    "questions": frozenset({"list", "reachability", "measure"}),
    "queue": frozenset({"status"}),
    "waiting": frozenset({"list"}),
    "workspace": frozenset({"emit", "landscape", "list-orphans", "branch-verdict"}),
    "worker": frozenset({"status"}),
    "loop": frozenset({"status", "list", "owner"}),
    "info": frozenset({"", "artifacts"}),
    "full-status": frozenset({""}),
    "signals": frozenset({""}),
    "capabilities": frozenset({""}),
    "cost": frozenset({""}),
    "tokens": frozenset({""}),
}
#: Commands of the `t3` entry point itself: given an overlay name they are another command, so that form is refused.
_CORE_COMMANDS = frozenset({"worker", "loop", "info", "capabilities", "cost", "tokens"})
#: Names whose value is no secret, so `printenv NAME` may print them.
SAFE_ENV_NAMES = frozenset(
    {"HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "PATH", "PWD", "SHELL", "TERM", "HOSTNAME"}
)


def has_flag(arg: str, name: str, *, abbrev: bool = False) -> bool:
    """Whether *arg* is the flag *name*; with *abbrev*, a long option also matches its prefixes, as GNU getopt does."""
    if name.startswith("--"):
        head = arg.partition("=")[0]
        return head.startswith("--") and head != "--" and name.startswith(head) if abbrev else head == name
    return arg.startswith("-") and not arg.startswith("--") and name[1] in arg[1:]


def _paths(words: Args, check: PathCheck) -> str | None:
    return next((reason for word in words if not word.startswith("-") and (reason := check(word))), None)


def gh(args: Args, check: PathCheck) -> str | None:
    del check
    if args[:1] == ("api",):
        return _gh_api(args[1:])
    group, verb = (*args, "", "")[:2]
    if verb not in _GH_READS.get(group, frozenset()):
        return f"gh `{f'{group} {verb}'.strip()}` is not a read on the allowlist"
    return "gh may not open a browser" if any(a in {"-w", "--web"} for a in args) else None


def _gh_api(args: Args) -> str | None:
    call = ApiCall.read(args)
    if call.unknown or call.joined:
        return "gh api takes only its read options, each a word of its own and its value the next word"
    if any(name not in _GH_API_READ_OPTIONS for name, _ in call.options):
        return "gh api may only read: no body, field, header, host or preview options"
    if call.method != "GET" or not call.endpoint or call.endpoint == "graphql" or _API_SECRET.search(call.endpoint):
        return "gh api may only GET an endpoint that carries no key, secret, token or hook"
    return None


_PS_FIELDS = "ID|Image|Command|CreatedAt|RunningFor|Ports|State|Status|Size|Names|Labels|Mounts|Networks|LocalVolumes"
_PS_PLACEHOLDER = rf"\{{\{{(?:json )?(?:\.(?:{_PS_FIELDS})|\.)\}}\}}"
_PS_FORMAT = re.compile(rf"^(?:table )?(?:{_PS_PLACEHOLDER}|[ ,:|/-]|\\t)+$")
_PS_FILTER = re.compile(r"^[a-z]+=[\w.:/*-]*$")
_PS_FLAGS = frozenset({"-a", "--all", "-q", "--quiet", "--no-trunc", "-s", "--size", "-l", "--latest"})


def docker(args: Args, check: PathCheck) -> str | None:
    """Only `docker ps`: the other read verbs (`top`, `inspect`, `logs`, `exec`) can print a container's environment."""
    del check
    if args[:1] != ("ps",):
        return "docker is allowed only as `docker ps`; top, inspect, logs and exec can print a container's environment"
    rest = list(args[1:])
    while rest:
        arg = rest.pop(0)
        name, has_value, value = arg.partition("=")
        if arg in _PS_FLAGS:
            continue
        if name in {"--format", "--filter", "-f", "-n", "--last"}:
            if not has_value:
                if not rest:
                    return f"docker ps {name} needs a value"
                value = rest.pop(0)
            if reason := _ps_value(name, value):
                return reason
            continue
        return f"docker ps option `{arg}` is not on the allowlist"
    return None


def _ps_value(name: str, value: str) -> str | None:
    if name == "--format":
        return (
            None
            if _PS_FORMAT.match(value)
            else "docker ps --format may name only container fields, never an environment"
        )
    if name in {"--filter", "-f"}:
        return None if _PS_FILTER.match(value) else "docker ps --filter takes a plain name=value"
    return None if value.isdigit() else "docker ps -n takes a number"


def printenv(args: Args, check: PathCheck) -> str | None:
    del check
    if args and set(args) <= SAFE_ENV_NAMES:
        return None
    return "printenv is allowed only for names that hold no secret: " + ", ".join(sorted(SAFE_ENV_NAMES))


def t3(args: Args, check: PathCheck) -> str | None:
    del check
    options = args[: args.index("--")] if "--" in args else args
    if "--help" in options or (args and set(args) <= {"--version"}):
        return None
    rest = list(args)
    overlay = bool(rest) and rest[0] not in T3_SEAMS and bool(_OVERLAY.match(rest[0]))
    if overlay:
        rest.pop(0)
    group, verb = (*rest, "", "")[:2]
    verbs = T3_SEAMS.get(group)
    if verbs is None or (verb not in verbs and not ("" in verbs and verb.startswith("-"))):
        return f"t3 `{f'{group} {verb}'.strip()}` is not one of the sanctioned seams or read verbs"
    if overlay and group in _CORE_COMMANDS:
        return f"`t3 {group}` is a core command: run it without the overlay name"
    if REQUIRED_FLAG.get(group, "") not in {*rest, ""}:
        return f"t3 {group} is allowed only as `t3 {group} {REQUIRED_FLAG[group]}`: the live form reaches a provider"
    return banned_flag_refusal(group, rest)


def find(args: Args, check: PathCheck) -> str | None:
    if _FIND_REFUSED & set(args):
        return "find may not run a command, delete or write a file"
    if _FIND_LINKS & set(args):
        return "find may not follow links or read its start points from a file"
    rest = list(args)
    while rest and (_FIND_GLOBAL.match(rest[0]) or rest[0] == "-D"):
        if rest.pop(0) == "-D" and rest:
            rest.pop(0)
    starts = []
    for word in rest:
        if word.startswith(("-", "!", "(")):
            break
        starts.append(word)
    values = [args[i + 1] for i, a in enumerate(args[:-1]) if a in {"-newer", "-samefile", "-anewer", "-cnewer"}]
    if reason := _paths(tuple(starts) + tuple(values), check):
        return reason
    return next((reason for start in starts or ["."] if (reason := check.root(start))), None)


def sed(args: Args, check: PathCheck) -> str | None:
    flags = [a for a in args if a.startswith("-")]
    words = [a for a in args if not a.startswith("-")]
    if "-n" not in flags or any(f not in {"-n", "-E", "-r"} for f in flags) or not words:
        return "sed is allowed only as `sed -n '<range>p' file` or `sed -n '/text/p' file`"
    if not _SED_SCRIPT.match(words[0]):
        return "sed is allowed only to print a line range or the lines matching a text"
    return _paths(tuple(words[1:]), check)


_PS_FORMS = frozenset({"aux", "auxww", "-ef", "-eF", "-A", "-e", "-f", "--forest"})


def ps(args: Args, check: PathCheck) -> str | None:
    del check
    if all(a in _PS_FORMS for a in args):
        return None
    return "ps is allowed only in the plain listing forms; a form that prints process environments is refused"
