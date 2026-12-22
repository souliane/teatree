from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

from teatree.config.branch_namespace import branch_prefix
from teatree.hooks.push_options import CI_SKIP_OPTION
from teatree.hooks.renovate_branch import RENOVATE_BRANCH_PREFIX

RENOVATE_REFS: Final = f"refs/heads/{RENOVATE_BRANCH_PREFIX}"
_FORCE: Final = frozenset({"-f", "--force", "--force-with-lease", "--force-if-includes"})
_DELETE: Final = frozenset({"-d", "--delete"})
_BULK: Final = frozenset({"--mirror", "--all", "--branches", "--prune", "--tags", "--follow-tags"})
_REPO_FLAG: Final = "--repo="
_PUSH_OPTION: Final = frozenset({"-o", "--push-option"})
_PLAIN: Final = frozenset(
    {
        "-u",
        "--set-upstream",
        "-q",
        "--quiet",
        "-v",
        "--verbose",
        "--progress",
        "--no-verify",
        "--verify",
        "--thin",
        "--no-thin",
        "--atomic",
        "--no-follow-tags",
        "--no-recurse-submodules",
        "-n",
        "--dry-run",
        "--porcelain",
    }
)


@dataclass(frozen=True, slots=True)
class Update:
    flag: str
    source: str
    destination: str

    @property
    def keeps_the_remote_history(self) -> bool:
        """A fast-forward (`` ``), or a ref the remote already holds at that commit (``=``), left as it is."""
        return self.flag in {" ", "="}


@dataclass(frozen=True, slots=True)
class DryRun:
    urls: tuple[str, ...]
    updates: tuple[Update, ...]

    @property
    def url(self) -> str:
        return self.urls[-1] if self.urls else ""

    def pinned_arguments(
        self, arguments: Sequence[str], *, leases: Sequence[str], refspecs: Sequence[str]
    ) -> list[str]:
        options = [word for word in _own_words(arguments) if not word.startswith(_REPO_FLAG)]
        return [*options, *leases, "--", self.url, *refspecs]


def _flags_of(argument: str) -> list[str]:
    if argument.startswith("--"):
        return [argument.partition("=")[0]]
    flags = []
    for letter in argument[1:]:
        flags.append(f"-{letter}")
        if letter == "o":
            break
    return flags


def positionals(arguments: Sequence[str]) -> list[str]:
    found: list[str] = []
    literal = False
    for argument in arguments:
        if literal or argument == "-" or not argument.startswith("-"):
            found.append(argument)
        elif argument == "--":
            literal = True
        elif argument.startswith(_REPO_FLAG):
            found.append(argument.removeprefix(_REPO_FLAG))
    return found


def destination_operand(arguments: Sequence[str]) -> list[str]:
    words: list[str] = []
    explicit: list[str] = []
    values = iter(arguments)
    for word in values:
        if word == "--":
            words += [word, *values]
        elif word.startswith(_REPO_FLAG):
            explicit.append(word.removeprefix(_REPO_FLAG))
        elif word.startswith("-") and word != "-" and _separate_value(word):
            next(values, None)
        else:
            words.append(word)
    return positionals(words)[:1] or explicit[-1:]


def _flag_refusal(flag: str) -> str:
    if flag in _FORCE:
        return f"{flag} is a force push"
    if flag in _DELETE:
        return f"{flag} deletes a ref"
    if flag in _BULK:
        return f"{flag} updates refs the rules do not name"
    if flag in _PUSH_OPTION:
        return f"{flag} is a push option, and a push option can set a merge request to merge"
    if flag not in _PLAIN:
        return f"{flag} is not an option the writer rules know"
    return ""


def _refspec_refusal(spec: str) -> str:
    if spec.startswith("+"):
        return "a refspec that starts with + is a force push"
    if spec.startswith(":"):
        return "a refspec with an empty source deletes a ref"
    if spec == "tag":
        return "a tag is not a factory branch"
    return ""


_KNOWN: Final = _FORCE | _DELETE | _BULK | _PUSH_OPTION | _PLAIN | {_REPO_FLAG.removesuffix("=")}
_JOINED_VALUE: Final = frozenset({"--push-option", "--force-with-lease", "--repo"})
_SEPARATE_VALUE_LONG: Final = frozenset({"--push-option", "--repo"})


def _own_words(arguments: Sequence[str]) -> list[str]:
    words: list[str] = []
    for argument in arguments:
        if argument == "--":
            break
        if argument != "-" and argument.startswith("-"):
            words.append(argument)
    return words


def _unexpected_value(word: str) -> str:
    name, joined, _value = word.partition("=")
    if word.startswith("--") and joined and name not in _JOINED_VALUE:
        return f"{name} takes no value, so {word} is not an option form the writer rules know"
    return ""


def _separate_value(word: str) -> str:
    takes_next = word in _SEPARATE_VALUE_LONG or (not word.startswith("--") and word.find("o") == len(word) - 1)
    return f"{word} takes its value as a separate word, which the writer rules do not follow" if takes_next else ""


def unknown_flag_refusal(arguments: Sequence[str]) -> str:
    for word in _own_words(arguments):
        if reason := _unexpected_value(word) or _separate_value(word):
            return reason
        if unknown := next((flag for flag in _flags_of(word) if flag not in _KNOWN), ""):
            return f"{unknown} is not an option the writer rules know"
    return ""


_QUIET: Final = frozenset({"-q", "--quiet"})


def _without_quiet(word: str) -> str:
    if word in _QUIET or word == "-" or not word.startswith("-") or word.startswith("--"):
        return "" if word in _QUIET else word
    kept = ""
    for index, letter in enumerate(word[1:], 1):
        if letter == "o":
            return f"-{kept}{word[index:]}"
        kept += "" if letter == "q" else letter
    return f"-{kept}" if kept else ""


def dry_run_arguments(arguments: Sequence[str]) -> list[str]:
    cut = arguments.index("--") if "--" in arguments else len(arguments)
    own = [word for word in map(_without_quiet, arguments[:cut]) if word]
    return ["--dry-run", "--porcelain", *own, "--dry-run", "--porcelain", *arguments[cut:]]


def refusal(arguments: Sequence[str]) -> str:
    literal = False
    for argument in arguments:
        if argument == "--":
            literal = True
        elif not literal and argument != "-" and argument.startswith("-") and argument != CI_SKIP_OPTION:
            if reason := _unexpected_value(argument):
                return reason
            for flag in _flags_of(argument):
                if reason := _flag_refusal(flag):
                    return reason
    return next((reason for spec in positionals(arguments) if (reason := _refspec_refusal(spec))), "")


def carries_ci_skip(arguments: Sequence[str]) -> bool:
    return CI_SKIP_OPTION in arguments[: arguments.index("--") if "--" in arguments else len(arguments)]


def factory_refs() -> str:
    return f"refs/heads/{branch_prefix()}"


def rescue_refs() -> str:
    return f"{factory_refs()}rescue/"


def wip_refs() -> str:
    return f"{rescue_refs()}wip/"


def ref_refusal(destination: str, carried: Collection[str] = ()) -> str:
    """*carried* names the refs outside the namespace that the pushing ticket's open merge request is the source of."""
    factory = factory_refs()
    if destination in carried:
        return ""
    if any(destination.startswith(refs) and destination != refs for refs in (factory, RENOVATE_REFS)):
        return ""
    return (
        f"{destination} is not {factory}<name> nor an existing Renovate branch; work that is not "
        f"finished can be kept as {rescue_refs()}<name>"
    )


def update_refusal(update: Update) -> str:
    if update.flag == "+":
        return f"{update.destination} would be a forced update"
    if update.flag == "-":
        return f"{update.destination} would be deleted"
    if update.flag == "*" and update.destination.startswith(RENOVATE_REFS):
        return f"{update.destination} would be a new branch in Renovate's namespace"
    return ref_refusal(update.destination)


def parse_porcelain(text: str) -> DryRun:
    urls: list[str] = []
    updates = []
    for line in text.splitlines():
        if line.startswith("To "):
            urls.append(line.removeprefix("To ").strip())
        elif "\t" in line:
            flag, spec, *_ = line.split("\t")
            source, _, destination = spec.partition(":")
            updates.append(Update(flag, source, destination))
    return DryRun(tuple(urls), tuple(updates))
