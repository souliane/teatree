"""The facts behind a work disposition: what git, the checkouts, the forge and the task store say about one branch.

Pure collection. Nothing here decides, deletes, pushes or fetches; :mod:`.verdict` turns
a :class:`WorkEvidence` into a verdict. Every git fact is read from the local object
store, so the answer is only as fresh as the last ``git fetch``.
"""

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import TypedDict

from teatree.core.cleanup.ignored_files import is_orchestration_debris
from teatree.core.worktree.branch_landed import merge_leaves_target_unchanged
from teatree.utils import git
from teatree.utils.run import CommandFailedError

_PATHSPEC_CHUNK = 400
_MENTION_LIMIT = 5
_STATUS_COLUMNS = 3
_SECONDS_PER_DAY = 86400.0


@dataclass(frozen=True, slots=True)
class CheckoutState:
    """One checkout holding the branch, with the work in it that no commit holds."""

    path: str
    dirty_paths: tuple[str, ...] = ()
    untracked_paths: tuple[str, ...] = ()
    unreadable: str = ""

    @property
    def has_uncommitted_work(self) -> bool:
        return bool(self.dirty_paths or self.untracked_paths or self.unreadable)


@dataclass(frozen=True, slots=True)
class ForgeFacts:
    """What the forge says; ``checked`` is False when it was not asked or could not answer."""

    checked: bool = False
    open_mr_url: str = ""
    merged_at_tip: bool = False


@dataclass(frozen=True, slots=True)
class LiveFacts:
    """What the task store says; ``checked`` is False when it was not asked or could not answer."""

    checked: bool = False
    active_tasks: tuple[int, ...] = ()
    unfinished_tickets: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkEvidence:
    """Every fact one verdict may use, serialisable as it stands."""

    repo: str
    branch: str
    target: str
    tip: str = ""
    target_tip: str = ""
    merge_base: str = ""
    error: str = ""
    on_target: bool = False
    remote_refs: tuple[str, ...] = ()
    upstream: str = ""
    upstream_gone: bool = False
    commits_on_no_remote: int = 0
    commits_ahead: int = 0
    unique_patches: tuple[str, ...] = ()
    unique_merges: tuple[str, ...] = ()
    net_paths: tuple[str, ...] = ()
    paths_present_now: tuple[str, ...] = ()
    paths_landed_once: tuple[str, ...] = ()
    paths_rewritten_on_target: tuple[str, ...] = ()
    merge_noop: bool = False
    landing_mentions: tuple[str, ...] = ()
    tip_age_days: float = 0.0
    checkouts: tuple[CheckoutState, ...] = ()
    stashes: tuple[str, ...] = ()
    forge: ForgeFacts = field(default_factory=ForgeFacts)
    live: LiveFacts = field(default_factory=LiveFacts)

    @property
    def share_present_now(self) -> float:
        return len(self.paths_present_now) / len(self.net_paths) if self.net_paths else 1.0

    @property
    def share_landed_once(self) -> float:
        return len(self.paths_landed_once) / len(self.net_paths) if self.net_paths else 1.0

    @property
    def paths_not_on_target(self) -> tuple[str, ...]:
        landed = set(self.paths_landed_once)
        return tuple(path for path in self.net_paths if path not in landed)

    @property
    def has_uncommitted_work(self) -> bool:
        return bool(self.stashes) or any(checkout.has_uncommitted_work for checkout in self.checkouts)


class _RemoteFacts(TypedDict):
    remote_refs: tuple[str, ...]
    upstream: str
    upstream_gone: bool
    commits_on_no_remote: int


class _CheckoutFacts(TypedDict):
    checkouts: tuple[CheckoutState, ...]
    stashes: tuple[str, ...]


class _ContentFacts(TypedDict):
    commits_ahead: int
    unique_patches: tuple[str, ...]
    unique_merges: tuple[str, ...]
    net_paths: tuple[str, ...]
    paths_present_now: tuple[str, ...]
    paths_landed_once: tuple[str, ...]
    paths_rewritten_on_target: tuple[str, ...]
    merge_noop: bool
    landing_mentions: tuple[str, ...]


ForgeProbe = Callable[[str, str], ForgeFacts]
LiveProbe = Callable[[str], LiveFacts]


@lru_cache(maxsize=512)
def _tree_entries(repo: str, commit: str) -> dict[str, str]:
    """``path -> blob`` for one commit, read once per process: a commit's tree never changes."""
    raw = git.run_strict_verbatim(repo=repo, args=["ls-tree", "-r", "-z", commit])
    entries: dict[str, str] = {}
    for record in raw.split("\0"):
        meta, tab, path = record.partition("\t")
        if tab:
            entries[path] = meta.split()[-1]
    return entries


class EvidenceCollector:
    """Reads the git facts about one branch of one repo, cheapest first."""

    def __init__(self, repo: str, target: str) -> None:
        self.repo = repo
        self.target = target

    def collect(self, branch: str, *, forge: ForgeProbe | None = None, live: LiveProbe | None = None) -> WorkEvidence:
        base = WorkEvidence(repo=self.repo, branch=branch, target=self.target)
        try:
            evidence = self._git_facts(base)
        except CommandFailedError as exc:
            return replace(base, error=f"git could not answer: {_first_line(exc)}")
        named = branch != evidence.tip
        return replace(
            evidence,
            forge=forge(self.repo, branch) if forge is not None and named else ForgeFacts(),
            live=live(branch) if live is not None and named else LiveFacts(),
        )

    def _git_facts(self, base: WorkEvidence) -> WorkEvidence:
        tip = self._rev(f"{base.branch}^{{commit}}")
        target_tip = self._rev(f"{self.target}^{{commit}}")
        merge_base = git.run_strict(repo=self.repo, args=["merge-base", target_tip, tip])
        on_target = git.check(repo=self.repo, args=["merge-base", "--is-ancestor", tip, target_tip])
        evidence = replace(base, tip=tip, target_tip=target_tip, merge_base=merge_base, on_target=on_target)
        evidence = replace(evidence, **self._remote_facts(base.branch, tip), **self._checkout_facts(base.branch))
        evidence = replace(evidence, tip_age_days=self._age_days(tip))
        if on_target:
            return evidence
        return replace(evidence, **self._content_facts(base.branch, tip, target_tip, merge_base))

    def _rev(self, ref: str) -> str:
        return git.run_strict(repo=self.repo, args=["rev-parse", "--verify", "--quiet", ref])

    def _remote_facts(self, branch: str, tip: str) -> _RemoteFacts:
        contains = git.run_strict(
            repo=self.repo, args=["for-each-ref", "--contains", tip, "--format=%(refname)", "refs/remotes"]
        )
        remote_refs = tuple(ref for ref in contains.splitlines() if ref and not ref.endswith("/HEAD"))
        tracking = git.run(
            repo=self.repo,
            args=["for-each-ref", "--format=%(upstream:short)|%(upstream:track)", f"refs/heads/{branch}"],
        )
        upstream, _, track = tracking.partition("|")
        on_no_remote = git.run_strict(repo=self.repo, args=["rev-list", "--count", tip, "--not", "--remotes"])
        return {
            "remote_refs": remote_refs,
            "upstream": upstream,
            "upstream_gone": track.strip() == "[gone]",
            "commits_on_no_remote": int(on_no_remote or 0),
        }

    def _checkout_facts(self, branch: str) -> _CheckoutFacts:
        listing = git.run_strict(repo=self.repo, args=["worktree", "list", "--porcelain"])
        paths = [
            block_path
            for block_path, block_branch in _worktree_blocks(listing)
            if block_branch == f"refs/heads/{branch}"
        ]
        stash_list = git.run_strict(repo=self.repo, args=["stash", "list", "--format=%gd %gs"])
        stashes = tuple(
            line for line in stash_list.splitlines() if f"WIP on {branch}:" in line or f"On {branch}:" in line
        )
        return {"checkouts": tuple(_checkout_state(path) for path in paths), "stashes": stashes}

    def _age_days(self, tip: str) -> float:
        stamp = git.run(repo=self.repo, args=["log", "-1", "--format=%ct", tip])
        return round((time.time() - int(stamp)) / _SECONDS_PER_DAY, 1) if stamp.isdigit() else 0.0

    def _content_facts(self, branch: str, tip: str, target_tip: str, merge_base: str) -> _ContentFacts:
        cherry = git.run_strict(repo=self.repo, args=["cherry", target_tip, tip])
        merges = git.run_strict(repo=self.repo, args=["rev-list", "--merges", f"{target_tip}..{tip}"])
        ahead = git.run_strict(repo=self.repo, args=["rev-list", "--count", f"{target_tip}..{tip}"])
        changed = git.run_strict_verbatim(
            repo=self.repo, args=["diff", "--name-only", "--no-renames", "-z", merge_base, tip]
        )
        net_paths = tuple(sorted(path for path in changed.split("\0") if path))
        tip_tree = _tree_entries(self.repo, tip)
        target_tree = _tree_entries(self.repo, target_tip)
        base_tree = _tree_entries(self.repo, merge_base)
        present = tuple(path for path in net_paths if tip_tree.get(path) == target_tree.get(path))
        present_set = set(present)
        history = self._target_history(target_tip, merge_base, [p for p in net_paths if p not in present_set])
        landed_once = tuple(path for path in net_paths if path in present_set or (path, tip_tree.get(path)) in history)
        rewritten = tuple(
            path
            for path in net_paths
            if target_tree.get(path) != base_tree.get(path) and target_tree.get(path) != tip_tree.get(path)
        )
        return {
            "commits_ahead": int(ahead or 0),
            "unique_patches": tuple(line[2:].strip() for line in cherry.splitlines() if line.startswith("+")),
            "unique_merges": tuple(sha for sha in merges.splitlines() if sha),
            "net_paths": net_paths,
            "paths_present_now": present,
            "paths_landed_once": landed_once,
            "paths_rewritten_on_target": rewritten,
            "merge_noop": bool(net_paths) and merge_leaves_target_unchanged(self.repo, tip, target_tip),
            "landing_mentions": self._landing_mentions(branch, target_tip, merge_base) if branch != tip else (),
        }

    def _target_history(self, target_tip: str, merge_base: str, paths: list[str]) -> set[tuple[str, str | None]]:
        """Every ``(path, blob)`` the target held since the merge-base; ``None`` marks a deletion."""
        seen: set[tuple[str, str | None]] = set()
        for start in range(0, len(paths), _PATHSPEC_CHUNK):
            chunk = paths[start : start + _PATHSPEC_CHUNK]
            args = ["log", "-m", "--no-renames", "--raw", "--no-abbrev", "-z", "--format="]
            raw = git.run_strict_verbatim(repo=self.repo, args=[*args, target_tip, f"^{merge_base}", "--", *chunk])
            seen.update(_raw_entries(raw))
        return seen

    def _landing_mentions(self, branch: str, target_tip: str, merge_base: str) -> tuple[str, ...]:
        log = git.run(
            repo=self.repo,
            args=["log", "--merges", "-F", f"--grep={branch}", "--format=%h %s", target_tip, f"^{merge_base}"],
        )
        return tuple(log.splitlines()[:_MENTION_LIMIT])


def _raw_entries(raw: str) -> Iterable[tuple[str, str | None]]:
    """``(path, new blob)`` pairs from ``git log --raw -z``; a deletion yields ``(path, None)``."""
    fields = [token for token in raw.split("\0") if token]
    index = 0
    while index < len(fields):
        meta = fields[index].strip()
        if not meta.startswith(":") or index + 1 >= len(fields):
            index += 1
            continue
        parts = meta.split()
        new_blob, status = parts[3], parts[4]
        yield fields[index + 1], (None if status.startswith("D") else new_blob)
        index += 2


def _worktree_blocks(listing: str) -> Iterable[tuple[str, str]]:
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        path = next((line[len("worktree ") :] for line in lines if line.startswith("worktree ")), "")
        branch = next((line[len("branch ") :] for line in lines if line.startswith("branch ")), "")
        if path:
            yield path, branch


def _checkout_state(path: str) -> CheckoutState:
    try:
        status = git.run_strict_verbatim(repo=path, args=["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    except CommandFailedError as exc:
        return CheckoutState(path=path, unreadable=f"git status failed: {_first_line(exc)}")
    dirty: list[str] = []
    untracked: list[str] = []
    records = iter(status.split("\0"))
    for record in records:
        if record[:1] in {"R", "C"}:
            next(records, None)
        changed = record[_STATUS_COLUMNS:]
        if not changed or is_orchestration_debris(changed):
            continue
        (untracked if record.startswith("??") else dirty).append(changed)
    return CheckoutState(path=path, dirty_paths=tuple(dirty), untracked_paths=tuple(untracked))


def _first_line(exc: Exception) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__
