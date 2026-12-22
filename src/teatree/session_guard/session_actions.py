import re
from collections.abc import Callable, Container, Mapping
from dataclasses import dataclass, replace
from itertools import starmap
from typing import Self
from urllib.parse import unquote, urlparse

from teatree.session_guard.command_inventory import (
    MCP_PREFIX,
    REPO_POST_VALUE_OPTIONS,
    ActionKind,
    CliCall,
    Destination,
    mcp_row,
    resolve_cli,
)
from teatree.session_guard.destination_proof import (
    GLAB_LOCAL_COMMANDS,
    GLAB_READ_VERBS,
    SINGLE_VALUED_OPTIONS,
    RemoteReader,
    ShellState,
    no_remotes,
    prefix_inert,
    push_flags_known,
    push_lands_on_origin,
    repo_slug,
)
from teatree.session_guard.embedded_programs import assignment_programs, command_assignments
from teatree.session_guard.git_commands import GIT_COMMAND_CLASS, GitClass, GitInvocation, git_config_assignment
from teatree.session_guard.http_read_proof import READ_METHODS, proves_http_read
from teatree.session_guard.shell_argv import FORGE_VALUE_FLAGS, Argv
from teatree.utils.default_branches import PROTECTED_BRANCHES
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.url_slug import ProjectLocation

type ToolInput = Mapping[str, object]
ANY_MCP_PREFIX = "mcp__"
CLEAR_TARGET = "clear "
HELP_FLAG = "--help"
WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
FOREIGN_READ_VERB = re.compile(r"(?:^|[_-])(?:get|list|search|read|fetch|view|query)(?:$|[_-])")
FORGE_READS = {
    **dict.fromkeys(("mr", "pr", "issue"), frozenset({"view", "list", "diff", "status", "checks"})),
    **dict.fromkeys(("ci", "run"), frozenset({"view", "list", "status", "trace", "watch"})),
    "repo": frozenset({"view"}),
    "release": frozenset({"view", "list"}),
    "auth": frozenset({"status"}),
}
FIELD_FLAGS = frozenset({"-f", "-F", "--field", "--raw-field", "--input"})
GIT_PUSH_VALUE_FLAGS = frozenset({"-o", "--push-option", "--receive-pack", "--exec", "--repo"})
PUSH_EVERY_BRANCH_FLAGS = frozenset({"--mirror", "--all", "--prune"})
PUSH_REMOVING_OPTIONS = ("--delete", "--prune", "--mirror", "--force", "--force-with-lease", "--force-if-includes")
CONFIG_READS = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l", "--show-origin"})
PUSH_ROUTING_KEY = re.compile(r"^(?:remote|push|url|branch)\.", re.IGNORECASE)
_ITERATION = re.compile(r"^(?:\d+|https?://\S+)$")
_MUTATION = re.compile(r"\bmutation\b", re.IGNORECASE)
_APPROVING_REVIEW = re.compile(r"event\W+approve", re.IGNORECASE)
SEVERITY = tuple(ActionKind)


REST_ACTIONS = (
    (re.compile(r"projects/.+/merge_requests/(?P<iid>\d+)/(?:un)?approve/?"), ActionKind.APPROVE),
    (re.compile(r"projects/.+/merge_requests/(?P<iid>\d+)/merge/?"), ActionKind.MERGE),
    (re.compile(r"projects/.+/merge_trains/merge_requests/(?P<iid>\d+)/?"), ActionKind.MERGE),
    (re.compile(r"repos/[^/]+/[^/]+/pulls/(?P<iid>\d+)/merge/?"), ActionKind.MERGE),
)
PULL_REVIEWS = re.compile(r"repos/[^/]+/[^/]+/pulls/(?P<iid>\d+)/reviews/?")


@dataclass(frozen=True, slots=True)
class GatedAction:
    kind: ActionKind
    target: str
    command: str
    link: str = ""
    removes_remote_work: bool = False
    directory: str = ""


def _refspec_removes(refspec: str) -> bool:
    return (refspec.startswith("+") and refspec != "+") or (refspec.startswith(":") and refspec != ":")


def _no_repo(_directory: str) -> str:
    return ""


def _not_recorded(_directory: str) -> bool:
    return False


@dataclass(frozen=True, slots=True)
class Ownership:
    branches: Container[str]
    current_branch: Callable[[str], str]
    cwd: str = ""
    remote_repo: Callable[[str], str] = _no_repo
    remotes: RemoteReader = no_remotes
    exported: Container[str] | None = None
    recorded_checkout: Callable[[str], bool] = _not_recorded


def pull_link(repo: str, subject: str, *, github: bool) -> str:
    if subject.startswith("http"):
        return subject
    if "/" not in repo or not subject.isdigit():
        return ""
    return (
        f"https://github.com/{repo}/pull/{subject}"
        if github
        else f"https://gitlab.com/{repo}/-/merge_requests/{subject}"
    )


@dataclass(frozen=True, slots=True)
class GitPush:
    pushed: list[str]
    command: str
    ownership: Ownership
    proven: bool = False

    def gated(self) -> GatedAction | None:
        action = self._classified()
        if action is None:
            return None
        return replace(action, removes_remote_work=self._removes_remote_work(), directory=self.ownership.cwd)

    def _removes_remote_work(self) -> bool:
        """A delete or a forced update, in any spelling git accepts: abbreviated, clustered or in a refspec."""
        remaining = iter(self.pushed)
        for token in remaining:
            name = token.partition("=")[0]
            if name == "--":
                return any(_refspec_removes(refspec) for refspec in remaining)
            if name in GIT_PUSH_VALUE_FLAGS and name == token:
                next(remaining, None)
            elif name.startswith("--"):
                if any(option.startswith(name) for option in PUSH_REMOVING_OPTIONS):
                    return True
            elif name.startswith("-"):
                if set(token[1:].partition("o")[0]) & {"d", "f"}:
                    return True
            elif _refspec_removes(token):
                return True
        return False

    def _classified(self) -> GatedAction | None:
        argv = Argv(["git", *self.pushed])
        positional = argv.words(GIT_PUSH_VALUE_FLAGS)
        flags = {token.partition("=")[0] for token in self.pushed if token.startswith("-")}
        remote = positional[0] if positional else argv.option("--repo")
        branches = []
        for refspec in positional[1:]:
            branch = (refspec.rpartition(":")[2] or refspec.partition(":")[0]).lstrip("+").removeprefix("refs/heads/")
            branches.append(self._current_branch() if branch == "HEAD" else branch)
        branches = branches or [self._current_branch()]
        if PUSH_EVERY_BRANCH_FLAGS & flags:
            return GatedAction(ActionKind.MERGE, "every branch", self.command)
        if PROTECTED_BRANCHES & set(branches):
            return GatedAction(ActionKind.MERGE, ",".join(branches), self.command)
        return self._to_origin(argv, remote, branches, tags="--tags" in flags)

    def _to_origin(self, argv: Argv, remote: str, branches: list[str], *, tags: bool) -> GatedAction | None:
        unproven = GatedAction(
            ActionKind.FOREIGN_PUSH, f"{slug_from_remote(remote or 'origin')}:{','.join(branches)}", self.command
        )
        landing = self._origin_landing(argv, remote)
        if landing is False:
            return unproven
        if tags:
            return GatedAction(ActionKind.FOREIGN_PUSH, "tags", self.command)
        if not all(branches):
            return GatedAction(ActionKind.UNNAMED_PUSH, "origin", self.command)
        if landing is None and not self.ownership.recorded_checkout(self.ownership.cwd):
            return unproven
        foreign = [branch for branch in branches if branch not in self.ownership.branches]
        return GatedAction(ActionKind.FOREIGN_PUSH, ",".join(foreign), self.command) if foreign else None

    def _current_branch(self) -> str:
        return self.ownership.current_branch(self.ownership.cwd)

    def _origin_landing(self, argv: Argv, remote: str) -> bool | None:
        """Whether the push lands on origin: ``None`` when only an unreadable checkout stops the proof."""
        if not (self.proven and push_flags_known(argv.options(GIT_PUSH_VALUE_FLAGS))):
            return False
        remotes = self.ownership.remotes(self.ownership.cwd)
        if remotes is not None:
            return push_lands_on_origin(remotes, remote)
        return None if remote in {"", "origin"} else False


@dataclass(frozen=True, slots=True)
class ForgeArgs:
    argv: Argv
    words: list[str]
    endpoint: str
    repo: str
    subject: str

    @classmethod
    def parse(cls, argv: Argv, ownership: Ownership) -> Self:
        words = argv.words()
        endpoint = cls.endpoint_of(words)
        named = argv.option("-R", "--repo") or cls.endpoint_repo(endpoint)
        repo = named if named or words[:1] == ["api"] else ownership.remote_repo(ownership.cwd)
        subject = next((word for word in words[2:] if _ITERATION.match(word)), "")
        return cls(argv, words, endpoint, repo, subject)

    @staticmethod
    def endpoint_of(words: list[str]) -> str:
        given = next(iter(words[1:2]), "")
        if words[:1] != ["api"] or not given:
            return ""
        endpoint = urlparse(given).path if "://" in given else given.partition("?")[0]
        return endpoint.lstrip("/").removeprefix("api/v4/")

    @staticmethod
    def endpoint_repo(endpoint: str) -> str:
        if endpoint.startswith("projects/"):
            return unquote(endpoint.split("/")[1])
        if endpoint.startswith("repos/"):
            return "/".join(endpoint.split("/")[1:3])
        return ""

    def api_writes(self) -> bool:
        methods = self.argv.methods("-X", "--method")
        if methods - READ_METHODS:
            return True
        if self.endpoint == "graphql":
            joined = " ".join(self.argv.tokens)
            fields = self.argv.values("-f", "-F", "--field", "--raw-field")
            queries = [value.partition("=")[2] for value in fields if value.startswith("query=")]
            return (
                bool(_MUTATION.search(joined))
                or "=@" in joined
                or self.argv.present("--input")
                or not queries
                or any(not self._literal_query(query) for query in queries)
            )
        return False if methods else self.argv.present(*FIELD_FLAGS)

    @staticmethod
    def _literal_query(value: str) -> bool:
        value = re.sub(r"(?m)^\s*#.*$", "", value).lstrip()
        return not any(char in value for char in "$`") and bool(re.match(r"(?:query\b|\{)", value))

    def _reads_only(self) -> bool:
        group, verb = self.words[0], next(iter(self.words[1:2]), "")
        return not verb or group == "search" or verb in FORGE_READS.get(group, ())

    def writes_publicly(self) -> bool:
        return self.api_writes() if self.words[:1] == ["api"] else bool(self.words) and not self._reads_only()

    def rest_action(self, command: str, *, github: bool) -> GatedAction | None:
        if self.words[:1] != ["api"] or not self.api_writes():
            return None
        return self.matched_action(command, github=github)

    def matched_action(self, command: str, *, github: bool) -> GatedAction | None:
        endpoint = unquote(self.endpoint)
        for pattern, kind in REST_ACTIONS:
            if found := pattern.fullmatch(endpoint):
                return replace(self, subject=found["iid"]).action(kind, command, github=github)
        found = PULL_REVIEWS.fullmatch(endpoint)
        if found and any(_APPROVING_REVIEW.search(token) for token in self.argv.tokens):
            return replace(self, subject=found["iid"]).action(ActionKind.APPROVE, command, github=github)
        return None

    def action(self, kind: ActionKind, command: str, *, github: bool) -> GatedAction:
        slug = repo_slug(self.repo)
        target = f"{slug}!{self.subject}" if self.subject else slug
        return GatedAction(kind, target, command, pull_link(slug, self.subject, github=github))


@dataclass(frozen=True, slots=True)
class GlabCommand:
    forge: ForgeArgs
    command: str

    def gated(self) -> GatedAction | None:
        match self.forge.words[:2]:
            case ["mr", "merge" | "accept"]:
                return self.forge.action(ActionKind.MERGE, self.command, github=False)
            case ["mr", "approve" | "revoke"]:
                return self.forge.action(ActionKind.APPROVE, self.command, github=False)
        if (rest := self.forge.rest_action(self.command, github=False)) is not None:
            return rest
        if not self._writes():
            return None
        return self.forge.action(ActionKind.PUBLIC_POST, self.command, github=False)

    def _writes(self) -> bool:
        words = self.forge.words
        if not words or words[0] in GLAB_LOCAL_COMMANDS:
            return False
        if words[0] == "api":
            return self.forge.api_writes()
        return len(words) > 1 and words[1] not in GLAB_READ_VERBS


@dataclass(frozen=True, slots=True)
class GhCommand:
    forge: ForgeArgs
    command: str

    def gated(self) -> GatedAction | None:
        match self.forge.words[:2]:
            case ["pr", "merge"]:
                return self.forge.action(ActionKind.MERGE, self.command, github=True)
            case ["pr", "review"] if self.forge.argv.present("--approve", "-a"):
                return self.forge.action(ActionKind.APPROVE, self.command, github=True)
        if (rest := self.forge.rest_action(self.command, github=True)) is not None:
            return rest
        if self.forge.writes_publicly():
            return self.forge.action(ActionKind.PUBLIC_POST, self.command, github=True)
        return None


@dataclass(frozen=True, slots=True)
class T3Command:
    argv: Argv
    command: str
    ownership: Ownership
    proven: bool

    def gated(self) -> GatedAction | None:
        calls = resolve_cli(self.argv.tokens[1:])
        actions = [action for call in calls if (action := self._action(call)) is not None]
        return min(actions, key=lambda action: SEVERITY.index(action.kind)) if actions else None

    def _action(self, call: CliCall) -> GatedAction | None:
        row = call.row
        if row.action is None or self._asks_for_help(call):
            return None
        match row.destination:
            case Destination.PUSH:
                checkout = _in(self.ownership, self.argv.option("--repo"))
                return GitPush(["origin", "HEAD"], self.command, checkout, self.proven).gated()
            case Destination.OPTION:
                return GatedAction(row.action, self.argv.option(*row.names), self.command)
            case Destination.REPO:
                repo = self.argv.option("--repo") or self._repo_after_verb(call)
                return GatedAction(row.action, repo, self.command)
        words = [word for word in call.rest if not word.startswith("-")]
        return GatedAction(row.action, " ".join([call.path, *words]), self.command)

    def _asks_for_help(self, call: CliCall) -> bool:
        # A leading --help is read eagerly and exits before the command body runs; any word before it may be a value.
        return self.proven and call.rest[:1] == (HELP_FLAG,)

    @staticmethod
    def _repo_after_verb(call: CliCall) -> str:
        positional = Argv(["t3", *call.rest]).words(frozenset(REPO_POST_VALUE_OPTIONS))
        return next((word for word in positional if not word.isdigit()), "")


@dataclass(frozen=True, slots=True, kw_only=True)
class HttpCommand:
    argv: Argv
    command: str
    unchanged: bool

    def gated(self) -> GatedAction | None:
        if self.unchanged and proves_http_read(self.argv):
            return None
        urls = [token.removeprefix("--url=") for token in self.argv.tokens[1:] if "://" in token]
        for url in urls:
            endpoint = ForgeArgs.endpoint_of(["api", url])
            forge = ForgeArgs(self.argv, ["api", url], endpoint, ForgeArgs.endpoint_repo(endpoint), "")
            github = ProjectLocation.of(url).host.endswith("github.com")
            if (action := forge.matched_action(self.command, github=github)) is not None:
                return action
        location = ProjectLocation.of(urls[0]) if urls else None
        target = f"{location.host}/{location.path}" if location else self.argv.program
        return GatedAction(ActionKind.PUBLIC_POST, target.rstrip("/"), self.command)


def _in(ownership: Ownership, directory: str) -> Ownership:
    return replace(
        ownership, cwd=ShellState.resolve_directory(ownership.cwd, directory) if directory else ownership.cwd
    )


def _gated_program(program: Argv, command: str, ownership: Ownership, *, unchanged: bool) -> GatedAction | None:
    unrepeated = unchanged and not program.repeats_any(SINGLE_VALUED_OPTIONS)
    proven = unrepeated and prefix_inert(program.prefix)
    match program.program:
        case "git":
            return GitCommand(program, command, ownership, proven).gated()
        case "glab":
            return GlabCommand(ForgeArgs.parse(program, ownership), command).gated()
        case "gh":
            return GhCommand(ForgeArgs.parse(program, ownership), command).gated()
        case "t3":
            launched = unrepeated and prefix_inert(program.prefix, launcher=True)
            return T3Command(program, command, ownership, launched).gated()
        case "curl" | "wget":
            return HttpCommand(argv=program, command=command, unchanged=unchanged).gated()
    return None


@dataclass(frozen=True, slots=True)
class GitCommand:
    argv: Argv
    command: str
    ownership: Ownership
    proven: bool

    def gated(self) -> GatedAction | None:
        invocation = self._invocation()
        if (routing := _push_routing_write(invocation)) is not None:
            return GatedAction(ActionKind.FOREIGN_PUSH, f"git config {routing}", self.command)
        configured = any(starmap(git_config_assignment, command_assignments(self.command)))
        if invocation.kind is GitClass.PUSH:
            checkout = _in(self.ownership, invocation.directory)
            proven = self.proven and invocation.known_globals and not configured
            return GitPush(invocation.rest, self.command, checkout, proven).gated()
        if invocation.known_globals and not configured and not invocation.unproven:
            return None
        if invocation.kind is GitClass.REMOTE_WRITE:
            pushed = invocation.rest
            if invocation.subcommand == "subtree" and pushed[:1] == ["push"]:
                pushed = pushed[1:]
            action = GitPush(pushed, self.command, self.ownership).gated()
            if action is not None and (action.kind is ActionKind.MERGE or action.removes_remote_work):
                return action
        return GatedAction(ActionKind.FOREIGN_PUSH, f"git {invocation.subcommand}".rstrip(), self.command)

    def _invocation(self) -> GitInvocation:
        invocation = GitInvocation.parse(self.argv.tokens)
        if not invocation.known_globals:
            for position, word in enumerate(self.argv.tokens[1:], start=1):
                if GIT_COMMAND_CLASS.get(word) in {GitClass.PUSH, GitClass.REMOTE_WRITE}:
                    return GitInvocation(
                        word, self.argv.tokens[position + 1 :], invocation.directory, known_globals=False
                    )
        return invocation


def _push_routing_write(invocation: GitInvocation) -> str | None:
    """The key a ``git config`` call writes when it changes where a later plain push lands."""
    if invocation.subcommand != "config" or CONFIG_READS & set(invocation.rest):
        return None
    words = [word for word in invocation.rest if not word.startswith("-")]
    key = next(iter(words), "")
    writes = len(words) > 1 or any(
        word.startswith(("--unset", "--add", "--replace", "--remove")) for word in invocation.rest
    )
    return key if PUSH_ROUTING_KEY.match(key) and writes else None


def _named_by_variable(program: Argv, command: str) -> Argv | None:
    """The program a ``$NAME`` word runs when the same command assigns NAME, so ``G=git; $G push`` is a git push."""
    word = program.tokens[0]
    if not word.startswith("$"):
        return None
    name = word.removeprefix("$").removeprefix("{").removesuffix("}")
    values = [value for assigned, value in command_assignments(command) if assigned == name]
    if not values or not (words := values[-1].strip("'\"").split()):
        return None
    return Argv([*words, *program.tokens[1:]], program.prefix)


def _mcp_action(tool_name: str, tool_input: ToolInput) -> GatedAction | None:
    row = mcp_row(tool_name)
    if row.action is None:
        return None
    if row.destination is Destination.CLEAR:
        return GatedAction(row.action, f"{CLEAR_TARGET}{tool_input.get(row.names[0], '')}", tool_name)
    destination = next((str(tool_input[name]) for name in row.names if tool_input.get(name)), "")
    return GatedAction(row.action, destination or tool_name.removeprefix(MCP_PREFIX), tool_name)


def _foreign_mcp_action(tool_name: str) -> GatedAction | None:
    if FOREIGN_READ_VERB.search(tool_name.rpartition("__")[2]):
        return None
    return GatedAction(ActionKind.PUBLIC_POST, tool_name, tool_name)


def gated_action(tool_name: str, tool_input: ToolInput, ownership: Ownership) -> GatedAction | None:
    actions = gated_actions(tool_name, tool_input, ownership)
    if not actions:
        return None
    chosen = min(actions, key=lambda action: SEVERITY.index(action.kind))
    return replace(chosen, removes_remote_work=any(action.removes_remote_work for action in actions))


def gated_actions(tool_name: str, tool_input: ToolInput, ownership: Ownership) -> list[GatedAction]:
    """Every gated action of one call, each program of a compound command on its own."""
    if tool_name.startswith(MCP_PREFIX):
        return [action] if (action := _mcp_action(tool_name, tool_input)) is not None else []
    if tool_name.startswith(ANY_MCP_PREFIX):
        return [action] if (action := _foreign_mcp_action(tool_name)) is not None else []
    if tool_name != "Bash":
        return []
    command = str(tool_input.get("command", ""))
    actions: list[GatedAction] = []
    programs = Argv.in_command(command)
    unchanged = not ShellState.environment_changed(programs, command, ownership.exported)
    candidates = [(program, unchanged and not program.relayed) for program in programs]
    candidates.extend((named, False) for program in programs if (named := _named_by_variable(program, command)))
    for value in assignment_programs(command, FORGE_VALUE_FLAGS):
        candidates.extend((program, False) for program in Argv.in_command(value))
    for program, program_unchanged in candidates:
        if program.program == "cd":
            ownership = replace(ownership, cwd=ShellState.after_cd(ownership.cwd, program.tokens))
        elif (action := _gated_program(program, command, ownership, unchanged=program_unchanged)) is not None:
            actions.append(action)
    return actions
