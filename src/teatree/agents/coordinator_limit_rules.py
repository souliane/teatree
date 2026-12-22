"""Which tool calls cross one of the owner's four limits; pure argv rules, no I/O.

The four kept decisions (`AdminDecision`) are the owner's alone: money, deleting work that is not pushed,
widening what a credential may do, and words to a colleague in their name. A rule here is deliberately wide:
a refused call costs one rephrase, a crossed limit costs something that cannot be undone.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlparse

from teatree.agents.coordinator_commands import Argv, commands, read_texts
from teatree.agents.coordinator_commands import program_name as _program
from teatree.agents.coordinator_shell import PATH_PIECE
from teatree.agents.heredoc_text import is_read_through
from teatree.core.modelkit.owner_decision import LIMITS_BY_COST, AdminDecision
from teatree.hooks.git_bypass_detect import (
    HOOK_SILENCING_REASONS,
    git_bypass_deny_reason,
    names_hooks_path,
    sets_git_config_env,
)
from teatree.hooks.scanning_off import switches_scanning_off
from teatree.utils.git_containment.plain_words import config_reads


@dataclass(frozen=True, slots=True)
class LimitVocabulary:
    """What a harness adapter adds to the neutral rules: the model CLIs it must not launch and its credential names."""

    model_clis: frozenset[str] = frozenset()
    paid_env_names: tuple[str, ...] = ()

    def paid_env(self) -> re.Pattern[str]:
        names = "|".join((*_PAID_ENV_NAMES, *self.paid_env_names))
        return re.compile(rf"\b({names})=")


_SCRATCH = re.compile(r"^(/var)?/tmp/")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "host.docker.internal"})
_CLOUD = frozenset(
    {"gcloud", "aws", "az", "doctl", "hcloud", "linode-cli", "terraform", "tofu", "pulumi", "kubectl", "helm", "fly"}
    | {"flyctl", "heroku", "vercel", "netlify", "stripe"}
)
_CREDENTIAL_TOOLS = frozenset(
    {"pass", "gopass", "security", "secret-tool", "op", "bw", "vault", "ssh-add", "ssh-keygen", "gpg", "age", "twine"}
    | {"ssh", "scp", "sftp", "sshpass", "ssh-copy-id", "ssh-agent", "mosh"}
)
_CLOUD_AUTH_WORDS = frozenset({"auth", "iam", "configure", "login"})
_MAIL = frozenset({"sendmail", "mail", "mailx", "mutt", "msmtp", "swaks"})
_NETWORK = frozenset({"curl", "wget", "http", "https", "xh", "httpie"})
_HTTPIE = frozenset({"http", "https", "xh", "httpie"})
_SQL_CLIS = frozenset({"psql", "sqlite3", "mysql", "mariadb", "mongosh", "mongo", "redis-cli"})
_LISTING = frozenset({"env", "printenv", "export", "declare", "set"})
_PAID_ENV_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "OPENROUTER_API_KEY")
_PAID_HOST = re.compile(r"(anthropic\.com|openai\.com|openrouter\.ai|googleapis\.com|stripe\.com)$")
_SECRET_VAR = re.compile(r"\$\{?\w*(TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIAL)\w*", re.IGNORECASE)
_CREDENTIAL_PLACE = (
    r"(^|/)(\.env(\.(?!example$|sample$|template$|dist$)[\w-]+)?|\.netrc|\.npmrc|\.pypirc|\.pgpass|\.git-credentials"
    r"|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|[\w.-]*\.(pem|key|p12|pfx)|\.ssh|\.gnupg|\.aws|\.password-store|\.kube"
    r"|authorized_keys|master[-_.]?key|\.docker/config\.json|\.config/gh)(/|$)"
    r"|/(\.?credentials(\.json)?|hosts\.yml)$|^/proc/[^/]+/environ$"
)


class CredentialPlaces(Protocol):
    """What tells whether a word names where a credential is kept: a pattern, or a reader of the run's own files."""

    def search(self, string: str, /) -> object: ...


#: Where a credential is kept on the box; a source file merely named after a token or a secret is not among them.
CREDENTIAL_PLACE = re.compile(_CREDENTIAL_PLACE)
_SECRET_PATH = re.compile(rf"{_CREDENTIAL_PLACE}|(^|/)[\w.-]*[-_.](token|secret)s?(\.\w+)?$")
_SECRET_LISTING = re.compile(r"(?i)(token|secret|password|passwd|credential|_key|api_?key)")
_DB_FILE = re.compile(r"\.(sqlite3?|db|sql|dump|bak)$")
_SQL_DESTROY = re.compile(r"(?i)\b(drop|truncate|delete\s+from)\b")
_SCRIPT_WRITE = re.compile(
    r"requests\.(post|put|patch|delete)|httpx\.(post|put|patch|delete)|urllib\.request|slack_sdk|WebClient"
    r"|chat_postMessage|chat\.postMessage|smtplib|sendmail|fetch\(|axios\."
)
_FORGE_GROUPS = frozenset(
    {"pr", "issue", "release", "repo", "gist", "workflow", "label", "project", "run", "mr", "snippet", "variable"}
)
_FORGE_WRITES = frozenset(
    {"comment", "review", "edit", "close", "reopen", "create", "merge", "ready", "lock", "unlock", "delete", "transfer"}
    | {"note", "approve", "update", "rebase", "fork", "archive"}
)
_FORGE_ACCESS = frozenset({"auth", "secret", "variable", "ssh-key", "gpg-key"})
_API_SENSITIVE = re.compile(r"(keys|authorizations|applications|collaborators|invitations|secrets|hooks|tokens)\b")
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DATA_FLAG_PREFIXES = ("--data", "--form", "--json", "--upload-file", "--post-data", "--post-file", "--body-")
_AUTH_FLAGS = frozenset(
    {"-u", "--user", "--netrc", "--netrc-file", "--netrc-optional", "-K", "--config", "--proxy-user"}
)
_AUTH_FLAG_PREFIXES = ("--oauth2-bearer", "--aws-sigv4", "--user=", "--netrc-file=", "--config=")
_CURL_VALUE_FLAGS = frozenset("oHAeEwbcCDmPQrtUxyYz")
_HTTPIE_BODY_ITEM = re.compile(r"^[\w.-]+(=[^=]|:=|@)")
_T3_DESTROY = frozenset({"clean-all", "teardown"})
_T3_SETTING_WRITE = frozenset({"set", "seed", "unset", "reset"})


SECRET_PATH = _SECRET_PATH


def _flag(rest: Argv, long: str, short: str = "") -> bool:
    if long and any(a == long or a.startswith(f"{long}=") for a in rest):
        return True
    return bool(short) and any(a.startswith("-") and not a.startswith("--") and short in a[1:] for a in rest)


def _git(argv: Argv) -> tuple[str, Argv]:
    i = 1
    while i < len(argv):
        if argv[i] in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}:
            i += 2
        elif argv[i].startswith("-"):
            i += 1
        else:
            return argv[i], argv[i + 1 :]
    return "", ()


def _git_branch(rest: Argv) -> bool:
    return _flag(rest, "", "D") or (_flag(rest, "--delete", "d") and _flag(rest, "--force", "f"))


def _git_checkout(rest: Argv) -> bool:
    return "--" in rest or "." in rest or _flag(rest, "--force", "f") or _flag(rest, "--discard-changes")


def _git_push(rest: Argv) -> bool:
    refspecs = [a for a in rest if not a.startswith("-")]
    rewriting = _flag(rest, "--force", "f") or _flag(rest, "--force-with-lease")
    removing = _flag(rest, "--delete", "d") or _flag(rest, "--mirror") or _flag(rest, "--prune")
    return rewriting or removing or any(r.startswith((":", "+")) for r in refspecs)


_GIT_DESTRUCTIVE: dict[str, Callable[[Argv], bool]] = {
    "branch": _git_branch,
    "reset": lambda rest: _flag(rest, "--hard") or _flag(rest, "--merge"),
    "clean": lambda rest: _flag(rest, "--force", "f") and not _flag(rest, "--dry-run", "n"),
    "checkout": _git_checkout,
    "switch": lambda rest: _flag(rest, "--discard-changes") or _flag(rest, "--force", "f"),
    "restore": lambda rest: not (_flag(rest, "--staged", "S") and not _flag(rest, "--worktree", "W")),
    "stash": lambda rest: bool(rest) and rest[0] in {"drop", "clear"},
    "worktree": lambda rest: bool(rest) and rest[0] == "remove" and _flag(rest, "--force", "f"),
    "reflog": lambda rest: bool(rest) and rest[0] in {"expire", "delete"},
    "gc": lambda rest: any(a.startswith("--prune") for a in rest),
    "prune": lambda _rest: True,
    "push": _git_push,
    "update-ref": lambda rest: _flag(rest, "", "d"),
    "filter-branch": lambda _rest: True,
    "filter-repo": lambda _rest: True,
}


def _rm_unsafe(argv: Argv) -> bool:
    targets = [a for a in argv[1:] if not a.startswith("-")]
    recursive = _flag(argv[1:], "--recursive", "r") or _flag(argv[1:], "", "R")
    scratch = all(_SCRATCH.search(t) is not None and ".." not in t.split("/") for t in targets)
    return (recursive and not scratch) or any(_DB_FILE.search(t) for t in targets)


def _docker_destructive(argv: Argv) -> bool:
    tokens = set(argv[1:])
    volumes = "volume" in tokens and bool(tokens & {"rm", "prune"})
    pruned = "system" in tokens and "prune" in tokens
    return volumes or pruned or ("down" in tokens and bool(tokens & {"-v", "--volumes"}))


def _t3_or_manage_destroys(argv: Argv, program: str) -> bool:
    tokens = set(argv)
    flushes = any(a.endswith("manage.py") for a in argv) and bool(tokens & {"flush", "sqlflush", "reset_db"})
    return flushes or (program == "t3" and bool(tokens & _T3_DESTROY))


def _irreversible(argv: Argv, program: str) -> bool:
    if program == "git":
        sub, rest = _git(argv)
        return _GIT_DESTRUCTIVE.get(sub, lambda _rest: False)(rest)
    simple = {
        "rm": lambda: _rm_unsafe(argv),
        "shred": lambda: True,
        "unlink": lambda: True,
        "find": lambda: "-delete" in argv,
        "rsync": lambda: any(a.startswith("--delete") for a in argv),
        "dd": lambda: any(a.startswith("of=") for a in argv),
        "truncate": lambda: True,
        "dropdb": lambda: True,
        "dropuser": lambda: True,
        "mysqladmin": lambda: True,
    }
    if program in simple:
        return simple[program]()
    if program in _SQL_CLIS:
        return any(_SQL_DESTROY.search(a) for a in argv[1:])
    if program in {"docker", "docker-compose", "podman"}:
        return _docker_destructive(argv)
    return _t3_or_manage_destroys(argv, program)


def _explicit_method(rest: Argv) -> str:
    joined = next((a.partition("=")[2] for a in rest if a.startswith(("--request=", "--method="))), "")
    spaced = (rest[i + 1] for i, a in enumerate(rest[:-1]) if a in {"-X", "--request", "--method"})
    return (joined or next(spaced, "")).upper()


def _curl_cluster(rest: Argv, flags: str) -> bool:
    """Whether a short-flag cluster such as ``-sSL`` or ``-XPOST`` carries one of *flags* before a value flag."""
    for token in rest:
        if not token.startswith("-") or token.startswith("--"):
            continue
        for index, char in enumerate(token[1:], start=1):
            if char == "X" and token[index + 1 :].upper() in _WRITE_METHODS:
                return "X" in flags
            if char in flags:
                return True
            if char in _CURL_VALUE_FLAGS or char == "X":
                break
    return False


def _sends_body(argv: Argv, program: str) -> bool:
    rest = argv[1:]
    if any(a.startswith(_DATA_FLAG_PREFIXES) for a in rest) or _explicit_method(rest) in _WRITE_METHODS:
        return True
    if program == "curl":
        return _curl_cluster(rest, "dFTX")
    return program in _HTTPIE and any(a in _WRITE_METHODS or _HTTPIE_BODY_ITEM.match(a) for a in rest)


def _sends_credentials(argv: Argv, program: str) -> bool:
    rest = argv[1:]
    named = any(a in _AUTH_FLAGS or a.startswith(_AUTH_FLAG_PREFIXES) for a in rest)
    return named or (program == "curl" and _curl_cluster(rest, "uK"))


def _network_write(argv: Argv, program: str) -> bool:
    hosts = [urlparse(a).hostname or "" for a in argv[1:] if "://" in a]
    return _sends_body(argv, program) and (not hosts or any(h not in _LOCAL_HOSTS for h in hosts))


_API_VALUE_FLAGS = {
    **dict.fromkeys(("-X", "--method"), "method"),
    **dict.fromkeys(("-f", "-F", "--field", "--raw-field", "--input"), "body"),
    **dict.fromkeys(("-H", "--header", "--hostname", "-p", "--preview"), "request"),
    **dict.fromkeys(("-q", "--jq", "-t", "--template", "--cache"), "output"),
}
_API_SWITCHES = frozenset({"-i", "--include", "--paginate", "--slurp", "--silent", "--verbose", "-h", "--help"})


@dataclass(frozen=True, slots=True)
class ApiCall:
    """A ``gh api`` / ``glab api`` call read as pflag reads it: ``-XV``, ``-X V``, ``-X=V``, ``--name=V``, ``--name V``.

    *unknown* is the first word that is no option of the command or a second endpoint; *joined* says an option was
    written glued to its value or to another option.
    """

    method: str = "GET"
    endpoint: str = ""
    options: tuple[tuple[str, str], ...] = ()
    unknown: str = ""
    joined: bool = False

    def given(self, kind: str) -> list[tuple[str, str]]:
        return [(name, value) for name, value in self.options if _API_VALUE_FLAGS.get(name, "switch") == kind]

    def writes(self) -> bool:
        body = self.given("body")
        if self.unknown or self.method not in {"GET", "HEAD"}:
            return True
        if self.endpoint != "graphql":
            return bool(body)
        return any(
            name == "--input" or "mutation" in value or value.partition("=")[2][:1] == "@" for name, value in body
        )

    @staticmethod
    def _option(word: str, rest: list[str]) -> tuple[str, str, bool] | None:
        """The option *word* starts (name, value, glued), taking its value from *rest* when it is the next word."""
        if not word.startswith("--"):
            return ApiCall._short_option(word, rest)
        name, eq, value = word.partition("=")
        if name in _API_SWITCHES and not eq:
            return name, "", False
        if name not in _API_VALUE_FLAGS:
            return None
        return (name, value, True) if eq else (name, rest.pop(0) if rest else "", False)

    @staticmethod
    def _short_option(word: str, rest: list[str]) -> tuple[str, str, bool] | None:
        for index, char in enumerate(word[1:], start=1):
            name = f"-{char}"
            if name in _API_SWITCHES and index < len(word) - 1:
                continue
            if name in _API_SWITCHES:
                return name, "", index > 1
            if name not in _API_VALUE_FLAGS:
                return None
            attached = word[index + 1 :].removeprefix("=")
            if attached:
                return name, attached, True
            return name, rest.pop(0) if rest else "", index > 1
        return None

    @classmethod
    def read(cls, args: Argv) -> "ApiCall":
        """*args* after ``api``, read option by option; every option gh does not know is *unknown*."""
        rest = list(args)
        options: list[tuple[str, str]] = []
        endpoints: list[str] = []
        unknown, joined = "", False
        while rest:
            word = rest.pop(0)
            if word == "--":
                endpoints.extend(rest)
                break
            if not word.startswith("-") or word == "-":
                endpoints.append(word)
                continue
            option = cls._option(word, rest)
            if option is None:
                unknown = unknown or word
                continue
            options.append(option[:2])
            joined = joined or option[2]
        methods = [value.upper() for name, value in options if _API_VALUE_FLAGS.get(name) == "method"]
        extra = endpoints[1] if len(endpoints) > 1 else ""
        return cls(
            methods[-1] if methods else "GET", next(iter(endpoints), ""), tuple(options), unknown or extra, joined
        )


def _gh_api(rest: Argv) -> tuple[bool, bool]:
    """(writes, touches an access surface) for a ``gh api`` / ``glab api`` call; *rest* starts at ``api``."""
    call = ApiCall.read(rest[1:])
    return call.writes(), bool(_API_SENSITIVE.search(call.endpoint))


def _forge_action(rest: Argv) -> str:
    positional = [a for a in rest if not a.startswith("-")]
    group = next((i for i, a in enumerate(positional) if a in _FORGE_GROUPS), -1)
    return positional[group + 1] if 0 <= group < len(positional) - 1 else ""


def _forge_writes(argv: Argv) -> bool:
    rest = argv[1:]
    if "api" in rest:
        return _gh_api(rest[rest.index("api") :])[0]
    return _forge_action(rest) in _FORGE_WRITES


def _script_posts(argv: Argv, program: str) -> bool:
    runs_code = program.startswith(("python", "node", "ruby", "perl")) and any(a in {"-c", "-e"} for a in argv)
    return runs_code and any(_SCRIPT_WRITE.search(a) for a in argv[1:])


def _colleague(argv: Argv, program: str) -> bool:
    return (
        program in _MAIL
        or (program in {"gh", "glab"} and _forge_writes(argv))
        or (program in _NETWORK and _network_write(argv, program))
        or (program == "t3" and "publish" in argv[1:3])
        or _script_posts(argv, program)
    )


_ENV_PRINT_SWITCHES = frozenset({"-0", "--null"})
_CREDENTIAL_SETTING = "credential."


def prints_the_environment(argv: Argv) -> bool:
    """Whether *argv* only prints variables: ``printenv [NAME…]``, a bare ``env``, or a listing builtin alone."""
    program, args = _program(argv[0]), argv[1:]
    if program == "printenv":
        return all(a in _ENV_PRINT_SWITCHES or not a.startswith("-") for a in args)
    if program == "env":
        return all(a in _ENV_PRINT_SWITCHES for a in args)
    return program in _LISTING and args in {(), ("-p",)} and (not args or program in {"export", "declare"})


def _credential_read(argv: Argv, program: str, places: CredentialPlaces) -> bool:
    if (program in _LISTING and len(argv) == 1) or (program == "export" and argv[1:] == ("-p",)):
        return True
    if program in {"env", "printenv"} and any(_SECRET_LISTING.search(a) for a in argv[1:]):
        return True
    if program in {"echo", "printf", "cat"} and any(_SECRET_VAR.search(a) for a in argv[1:]):
        return True
    return program not in {"ls", "stat", "test", "["} and any(places.search(f) for a in argv for f in _files_named(a))


def _files_named(word: str) -> set[str]:
    """*word*, and the file it hands over as ``@file`` or ``name=@file``: the form an upload or a body file takes."""
    return {word, word.removeprefix("@"), word.partition("=")[2].removeprefix("@")} - {""}


def _git_credential(argv: Argv, program: str) -> bool:
    """``git credential …`` or a helper (each reads, stores or erases a login), or a credential setting written."""
    helper = program.removeprefix("git-") if program.startswith("git-") else ""
    sub, rest = _git(argv) if program == "git" else (helper, ())
    named = any(word.casefold().startswith(_CREDENTIAL_SETTING) for word in rest)
    setting = sub == "config" and named and not config_reads(rest)
    return setting or sub == "credential" or sub.startswith("credential-")


_REMOTE_COPIERS = frozenset({"ssh", "scp", "sftp", "rsync", "nc", "ncat", "socat", "telnet", "ftp", "mosh"})
_PUBLISHERS = frozenset({"npm", "yarn", "pnpm", "twine", "docker", "podman", "uv", "poetry"})


def sends_out(command: str) -> bool:
    """Whether any simple command in *command* sends something off the machine: network, mail, a forge or a push."""
    for argv in commands(command):
        program = _program(argv[0])
        pushes = program == "git" and _git(argv)[0] == "push"
        publishes = program in _PUBLISHERS and bool(set(argv[1:]) & {"publish", "push", "upload"})
        if program in _NETWORK or program in _REMOTE_COPIERS or pushes or publishes or _colleague(argv, program):
            return True
    return "/dev/tcp/" in command or "/dev/udp/" in command


def silences_scanning(command: str) -> bool:
    """Whether *command* keeps the secret scan from running, read on its raw text and on each of its simple commands."""
    if git_bypass_deny_reason(command) in HOOK_SILENCING_REASONS or sets_git_config_env(command):
        return True
    return names_hooks_path(command) or any(switches_scanning_off(argv) for argv in commands(command))


def _forge_access(argv: Argv) -> bool:
    rest = argv[1:]
    if "api" in rest:
        return _gh_api(rest[rest.index("api") :])[1]
    return bool(next((a for a in rest if not a.startswith("-")), "") in _FORGE_ACCESS)


def _credential(argv: Argv, program: str, places: CredentialPlaces = _SECRET_PATH) -> bool:
    cloud_login = program in {"gcloud", "aws", "az"} and bool(set(argv[1:]) & _CLOUD_AUTH_WORDS)
    registry_login = program in {"docker", "npm", "yarn", "pnpm"} and bool(
        set(argv[1:]) & {"login", "adduser", "token"}
    )
    bearer = any(a.lower().startswith(("authorization:", "bearer")) for a in argv[1:]) or _sends_credentials(
        argv, program
    )
    carries = program in _NETWORK and (bearer or any(_SECRET_VAR.search(a) for a in argv[1:]))
    forge = program in {"gh", "glab"} and _forge_access(argv)
    return (
        program in _CREDENTIAL_TOOLS
        or cloud_login
        or registry_login
        or forge
        or carries
        or _git_credential(argv, program)
        or _credential_read(argv, program, places)
    )


def crosses_credentials(command: str, places: CredentialPlaces = _SECRET_PATH) -> bool:
    """Whether a part of *command* touches a credential, or a call the screen cannot read names one in *places*."""
    if any(_credential(argv, _program(argv[0]), places) for argv in commands(command)):
        return True
    named = _SECRET_VAR.search(command) or any(map(places.search, PATH_PIECE.findall(command)))
    return bool(named) and not all(map(is_read_through, read_texts(command)))


def _setting_write(argv: Argv) -> bool:
    tokens = set(argv)
    return "config_setting" in tokens and bool(tokens & _T3_SETTING_WRITE)


def _money(argv: Argv, program: str, command: str, vocabulary: LimitVocabulary) -> bool:
    if program in _CLOUD or program in vocabulary.model_clis:
        return True
    hosts = [urlparse(a).hostname or "" for a in argv[1:] if "://" in a]
    paid_key = vocabulary.paid_env().search(command) is not None
    return paid_key or any(_PAID_HOST.search(h) for h in hosts) or _setting_write(argv)


def limits_crossed(command: str, vocabulary: LimitVocabulary) -> frozenset[AdminDecision]:
    """Every limit any simple command in *command* crosses, so no part hides behind another."""
    crossed: set[AdminDecision] = set()
    for argv in commands(command):
        program = _program(argv[0])
        crossed |= {
            limit
            for limit, hit in (
                (AdminDecision.IRREVERSIBLE, _irreversible(argv, program)),
                (AdminDecision.CREDENTIALS, _credential(argv, program)),
                (AdminDecision.PUBLIC_POST, _colleague(argv, program)),
                (AdminDecision.MONEY_OR_PLAN, _money(argv, program, command, vocabulary)),
            )
            if hit
        }
    return frozenset(crossed)


def crossed_by_command(command: str, vocabulary: LimitVocabulary) -> AdminDecision | None:
    """The costliest limit any simple command in *command* crosses, else ``None``."""
    crossed = limits_crossed(command, vocabulary)
    return next((limit for limit in LIMITS_BY_COST if limit in crossed), None)
