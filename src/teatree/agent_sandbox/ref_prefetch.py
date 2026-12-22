"""Before a run starts the worker fetches the forge refs its task names into the ticket's checkouts."""

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import httpx

from teatree.agent_sandbox.dispatch_settlement import PARK_DEFERRALS, PARK_SECONDS, park_dispatch, times_parked
from teatree.backends.errors import IssueNotFoundError
from teatree.cleanup_proof.live_remote import LS_REMOTE_TIMEOUT_SECONDS, ls_remote
from teatree.core.backend_registry import get_backend_provider
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.utils.git_run import git_env_non_interactive, run_with_status
from teatree.utils.run import TimeoutExpired

logger = logging.getLogger(__name__)

MAX_FETCHED = 50
MISSING_MARKER = "the forge has no ref the task names"
UNREADABLE_MARKER = "the forge could not be asked for the refs the task names"
EXPLICIT_REF = re.compile(r"(?<![\w./-])(?:refs/(?:heads|tags)/|origin/)\w[\w./-]*")
WORD = re.compile(r"\w[\w./-]*")
SYMBOLIC_REFS = frozenset({"refs/heads/HEAD"})


def _without_trailing_punctuation(token: str) -> str:
    return token.rstrip("./")


def _explicit_matches(text: str) -> list[str]:
    return [
        match.group().partition("..")[0]
        for match in EXPLICIT_REF.finditer(text)
        if not match.group().endswith("/") and not text.startswith("<", match.end())
    ]


@dataclass(frozen=True, slots=True)
class NamedRefs:
    explicit: frozenset[str]
    words: frozenset[str]
    required: frozenset[str]  # an origin/ name may be a plan's prose, so only a refs/ spelling defers

    @classmethod
    def from_text(cls, text: str) -> "NamedRefs":
        explicit = {
            _without_trailing_punctuation(
                f"refs/heads/{match.removeprefix('origin/')}" if match.startswith("origin/") else match
            )
            for match in _explicit_matches(text)
        }
        spelled_in_full = {
            _without_trailing_punctuation(match) for match in _explicit_matches(text) if match.startswith("refs/")
        }
        return cls(
            frozenset(explicit - SYMBOLIC_REFS),
            frozenset(_without_trailing_punctuation(word) for word in WORD.findall(text)),
            frozenset(spelled_in_full - SYMBOLIC_REFS),
        )

    def __or__(self, other: "NamedRefs") -> "NamedRefs":
        return NamedRefs(self.explicit | other.explicit, self.words | other.words, self.required | other.required)


@dataclass(frozen=True, slots=True)
class Prefetch:
    missing: tuple[str, ...] = ()
    unreadable: str = ""
    explicit: bool = False


def _issue_description(ticket: Ticket) -> str:
    if not ticket.issue_url:
        return ""
    try:
        host = get_backend_provider().get_code_host_for_url(get_overlay_for_ticket(ticket), ticket.issue_url)
        issue = host.get_issue(ticket.issue_url) if host is not None else {}
    except (httpx.HTTPError, IssueNotFoundError) as exc:
        logger.warning("the issue %s could not be read for the refs it names: %s", ticket.issue_url, exc)
        return ""
    return next((issue[key] for key in ("description", "body") if isinstance(issue.get(key), str)), "")


def _issue_text(ticket: Ticket) -> str:
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    return "\n".join((str(extra.get("issue_title", "")), _issue_description(ticket)))


def _forge_refs(checkout: Path) -> dict[str, str] | None:
    lines = ls_remote(str(checkout), "origin")
    if lines is None:
        return None
    pairs = (line.partition("\t") for line in lines)
    return {
        ref: sha for sha, _, ref in pairs if ref.startswith(("refs/heads/", "refs/tags/")) and not ref.endswith("^{}")
    }


def _local_refs(checkout: Path) -> dict[str, str]:
    listing = run_with_status(
        repo=str(checkout),
        args=["for-each-ref", "--format=%(refname) %(objectname)", "refs/tags", "refs/remotes/origin"],
        env=git_env_non_interactive(),
        timeout=LS_REMOTE_TIMEOUT_SECONDS,
    ).stdout
    held = dict(line.split(" ", 1) for line in listing.splitlines() if " " in line)
    return {
        (ref.replace("refs/remotes/origin/", "refs/heads/", 1) if ref.startswith("refs/remotes/origin/") else ref): sha
        for ref, sha in held.items()
    }


def _refspec(ref: str) -> str:
    if ref.startswith("refs/tags/"):
        return f"{ref}:{ref}"
    return f"+{ref}:refs/remotes/origin/{ref.removeprefix('refs/heads/')}"


def _fetch(checkout: Path, refs: list[str]) -> bool:
    result = run_with_status(
        repo=str(checkout),
        args=["fetch", "--no-tags", "origin", *(_refspec(ref) for ref in refs)],
        env=git_env_non_interactive(),
        timeout=LS_REMOTE_TIMEOUT_SECONDS,
    )
    return result.returncode == 0


def _wanted(branch: str, target: str, named: NamedRefs, forge: dict[str, str]) -> list[str]:
    always = sorted(f"refs/heads/{name}" for name in (branch, target) if name)
    by_word = sorted(ref for ref in forge if ref.split("/", 2)[2] in named.words)
    in_priority_order = [*always, *sorted(named.explicit), *by_word]
    return list(dict.fromkeys(ref for ref in in_priority_order if ref in forge))[:MAX_FETCHED]


def _prefetch(ticket: Ticket, asked_for: NamedRefs, named: NamedRefs) -> Prefetch:
    checkouts = [
        (Path(worktree.worktree_path), worktree.branch)
        for worktree in ticket.worktrees.all()
        if worktree.worktree_path and Path(worktree.worktree_path).is_dir()
    ]
    if not checkouts:
        return Prefetch()
    found: set[str] = set()
    try:
        for checkout, branch in checkouts:
            forge = _forge_refs(checkout)
            if forge is None:
                return Prefetch(unreadable=f"{checkout.name} did not answer", explicit=bool(asked_for.required))
            held = _local_refs(checkout)
            target = resolve_target_branch(ticket, str(checkout)).removeprefix("origin/")
            lacking = [ref for ref in _wanted(branch, target, named, forge) if held.get(ref) != forge[ref]]
            if lacking and not _fetch(checkout, lacking):
                reason = f"fetching {', '.join(lacking)} into {checkout.name} failed"
                return Prefetch(unreadable=reason, explicit=bool(asked_for.required))
            found |= forge.keys()
    except (TimeoutExpired, OSError) as exc:
        return Prefetch(unreadable=type(exc).__name__, explicit=bool(asked_for.required))
    return Prefetch(missing=tuple(sorted(asked_for.required - found)))


def prefetch_named_refs(task: Task) -> Prefetch:
    asked_for = NamedRefs.from_text(f"{task.execution_reason}\n{task.subject}")
    return _prefetch(task.ticket, asked_for, asked_for | NamedRefs.from_text(_issue_text(task.ticket)))


def fetch_refs(ticket: Ticket, refs: list[str]) -> Prefetch:
    """A run's own fetch: each name is a branch unless spelled ``refs/...``, and one the forge lacks is missing."""
    spelled = " ".join(ref if ref.startswith("refs/") else f"refs/heads/{ref.removeprefix('origin/')}" for ref in refs)
    asked_for = NamedRefs.from_text(spelled)
    return _prefetch(ticket, asked_for, asked_for)


def refs_park(task: Task) -> TaskAttempt | None:
    outcome = prefetch_named_refs(task)
    if outcome.unreadable:
        logger.warning("task %s: its refs were not prefetched: %s", task.pk, outcome.unreadable)
        if outcome.explicit and times_parked(task, UNREADABLE_MARKER) < PARK_DEFERRALS:
            return park_dispatch(task, f"{UNREADABLE_MARKER} ({outcome.unreadable})", seconds=PARK_SECONDS)
        return None
    if not outcome.missing:
        return None
    reason = f"{MISSING_MARKER}: {', '.join(outcome.missing)}"
    if times_parked(task, MISSING_MARKER) < PARK_DEFERRALS:
        return park_dispatch(task, reason, seconds=PARK_SECONDS)
    logger.warning("task %s starts without the refs it names: %s", task.pk, ", ".join(outcome.missing))
    return None
