"""Pairwise overlap of one repo's open PR heads: which fold, which wait, which merge first.

The merge keystone and the red-PR fix dispatch both ask :func:`overlap_refusal` before they
act, so two PRs that edit the same lines are serialised (older PR number first) instead of
both being worked or merged and the second one conflicting. A conflict between the two tips counts only on
a path both PRs change against their own target, so drift of the target between two branch points never
orders them. An older PR that is a draft,
stands on a review hold, or conflicts with its own target branch cannot merge first, so it
holds nothing back.

A carrier PR declares its merge round with one ``Carries: <url> <url>`` line; its members freeze
and are left out of the comparison.
"""

import itertools
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import PullRequest, ReviewVerdict, Ticket
from teatree.core.models.carrier_freeze import carry, frozen_by_carrier, release_carry
from teatree.core.models.review_verdict import HeadVerdictState
from teatree.core.worktree.branch_currency import GIT_READ_TIMEOUT_SECONDS, GIT_TIMED_OUT, predict_merge_conflicts
from teatree.core.worktree.clone_paths import ensure_declared_clone, matching_clone
from teatree.core.worktree.clone_provision import CloneRefusedError
from teatree.types import RawAPIDict
from teatree.url_classify import repo_and_iid
from teatree.utils.git import git_env_without_overrides
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

_FORGE_READ_FAILURES = (BackendResolutionError, LookupError, OSError, RuntimeError, ValueError, TimeoutExpired)
_OPEN_STATE = "open"
_MIN_HEADS_TO_COMPARE = 2
CARRIES_MARKER = "Carries:"
_CARRIES_LINE = re.compile(rf"^{CARRIES_MARKER}[ \t]*(?P<urls>.*)$", re.MULTILINE)
_TRAILING_PUNCTUATION = ",.;)"
STALE_AFTER = timedelta(days=30)


class OpenHeadsUnreadableError(RuntimeError):
    """The forge did not name every open head; an empty answer here would read as 'nothing overlaps'."""


class OverlapVerdict(StrEnum):
    FOLD = "fold"
    FREEZE = "freeze"
    ORDER = "order"
    SHARED = "shared"
    UNREADABLE = "unreadable"


class OpenPrLister(Protocol):
    def list_prs(self, *, repo: str, state: str = "", author: str = "") -> list[RawAPIDict]: ...

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str: ...


@dataclass(frozen=True, slots=True)
class OpenHead:
    pr_id: int
    sha: str
    ticket_id: int | None = None
    carries: frozenset[int] = field(default_factory=frozenset)
    draft: bool = False
    held: bool = False
    unmergeable: bool = False
    target: str = ""
    stale: bool = False

    @property
    def cannot_merge_first(self) -> str:
        """Why this head merges before nothing, or ``""`` when it can."""
        reasons = (
            (self.draft, "it is a draft"),
            (self.held, "a review holds it"),
            (self.unmergeable, "it conflicts with its target"),
            (self.stale, f"nobody touched it for {STALE_AFTER.days} days"),
        )
        return next((why for flagged, why in reasons if flagged), "")


@dataclass(frozen=True, slots=True)
class PairOverlap:
    older: OpenHead
    newer: OpenHead
    verdict: OverlapVerdict
    conflict_paths: tuple[str, ...]
    shared_paths: tuple[str, ...]


_REMEMBERED_PAIRS: ContextVar[dict[tuple[str, int, frozenset[OpenHead]], tuple[PairOverlap, ...]] | None] = ContextVar(
    "remembered_overlap_pairs", default=None
)


@contextmanager
def overlaps_remembered() -> Iterator[None]:
    """Compare one PR against one set of open heads once per scope; outside a scope every call reads git afresh.

    A scope opened inside another one keeps the outer one's comparisons.
    """
    if _REMEMBERED_PAIRS.get() is not None:
        yield
        return
    token = _REMEMBERED_PAIRS.set({})
    try:
        yield
    finally:
        _REMEMBERED_PAIRS.reset(token)


def parse_carries(body: str) -> tuple[str, ...]:
    """The URLs of the body's single ``Carries:`` line; two or more such lines are ambiguous and declare nothing."""
    lines = _CARRIES_LINE.findall(body)
    if len(lines) != 1:
        return ()
    tokens = (token.rstrip(_TRAILING_PUNCTUATION) for token in lines[0].split())
    return tuple(token for token in tokens if token.startswith(("http://", "https://")))


def carried_pr_ids(body: str, *, repo: str) -> frozenset[int]:
    """The numbers of *repo*'s PRs the body's ``Carries:`` line names; other repos' PRs are not this repo's heads."""
    pairs = (repo_and_iid(url) for url in parse_carries(body))
    return frozenset(pair[1] for pair in pairs if pair and pair[0].casefold() == repo.casefold())


def record_carry_freeze(*, carrier_ticket: Ticket, carrier_url: str, member_urls: Sequence[str]) -> None:
    """Declare the round as exactly *member_urls*: freeze each member, release one the carrier no longer names."""
    dropped = [url for url in carrier_ticket.extra.get("carries") or [] if url not in member_urls]
    for pull_request in PullRequest.objects.filter(url__in=dropped).select_related("ticket"):
        release_carry(pull_request.ticket, carrier_url)
    members = PullRequest.objects.filter(url__in=member_urls).exclude(ticket=carrier_ticket).select_related("ticket")
    for pull_request in members:
        carry(pull_request.ticket, carrier_url)
    if member_urls:
        carrier_ticket.merge_extra(set_keys={"carries": list(member_urls)})
    else:
        carrier_ticket.merge_extra(pop_keys=["carries"])


def record_published_round(*, carrier_url: str, member_urls: Sequence[str]) -> bool:
    """Record the round a published carrier body declares; ``False`` when no ticket tracks the carrier PR."""
    carrier = PullRequest.objects.recorded_row(carrier_url)
    if carrier is None:
        return False
    record_carry_freeze(carrier_ticket=carrier.ticket, carrier_url=carrier_url, member_urls=member_urls)
    return True


def _head_sha(raw: Mapping[str, object], *, host: OpenPrLister, repo: str, pr_id: int) -> str:
    head = raw.get("head")
    listed = head.get("sha") if isinstance(head, Mapping) else raw.get("sha") or raw.get("headRefOid")
    sha = str(listed or "")
    if sha:
        return sha
    try:
        return host.fetch_live_head_sha(slug=repo, pr_id=pr_id).strip()
    except _FORGE_READ_FAILURES:
        return ""


def _conflicts_with_its_target(raw: Mapping[str, object]) -> bool:
    """The forge reports this PR in conflict with its own target: GitLab ``has_conflicts``, GitHub ``mergeable``.

    Such a PR can never merge first, so a trial merge of its tip against a newer tip only measures how far
    the target moved since it was cut, not an overlap between the two changes.
    """
    return raw.get("has_conflicts") is True or raw.get("mergeable") is False


def _is_stale(raw: Mapping[str, object]) -> bool:
    """Nobody touched this PR for ``STALE_AFTER``, so no newer PR waits for it; an unreadable stamp is not stale."""
    updated = raw.get("updated_at") or raw.get("updatedAt")
    try:
        return isinstance(updated, str) and datetime.now(UTC) - datetime.fromisoformat(updated) > STALE_AFTER
    except ValueError:
        return False


def target_branch_of(raw: Mapping[str, object]) -> str:
    """The branch this PR merges into: GitLab ``target_branch``, GitHub ``base.ref``; ``""`` when the forge omits it."""
    if isinstance(target := raw.get("target_branch"), str):
        return target
    base = raw.get("base")
    return str(base.get("ref") or "") if isinstance(base, Mapping) else ""


def read_open_heads(repo: str, *, host: OpenPrLister) -> tuple[OpenHead, ...]:
    """Every open head of *repo* from one forge list call plus a live-head read per entry it names no head for.

    Raises :class:`OpenHeadsUnreadableError` when the list or any head is unreadable.
    """
    try:
        listed = host.list_prs(repo=repo, state=_OPEN_STATE)
    except _FORGE_READ_FAILURES as exc:
        msg = f"the open PRs of {repo} could not be listed: {exc}"
        raise OpenHeadsUnreadableError(msg) from exc
    pr_ids = [pr_id for raw in listed if isinstance(pr_id := raw.get("number") or raw.get("iid"), int)]
    if len(pr_ids) != len(listed):
        msg = f"the open PR list of {repo} carries an entry with no PR number"
        raise OpenHeadsUnreadableError(msg)
    ticket_by_iid = dict(
        PullRequest.objects.filter(repo__iexact=repo, iid__in=[str(pr_id) for pr_id in pr_ids]).values_list(
            "iid", "ticket_id"
        )
    )
    heads = []
    for raw, pr_id in zip(listed, pr_ids, strict=True):
        if not (sha := _head_sha(raw, host=host, repo=repo, pr_id=pr_id)):
            msg = f"the head of {repo}#{pr_id} could not be read"
            raise OpenHeadsUnreadableError(msg)
        body = str(raw.get("body") or raw.get("description") or "")
        heads.append(
            OpenHead(
                pr_id=pr_id,
                sha=sha,
                ticket_id=ticket_by_iid.get(str(pr_id)),
                carries=carried_pr_ids(body, repo=repo),
                draft=bool(raw.get("draft") or raw.get("isDraft")),
                held=ReviewVerdict.objects.effective_state_at(slug=repo, pr_id=pr_id, head_sha=sha)
                is HeadVerdictState.HOLD,
                unmergeable=_conflicts_with_its_target(raw),
                target=target_branch_of(raw),
                stale=_is_stale(raw),
            )
        )
    return tuple(heads)


def _git(repo_dir: str, *args: str) -> tuple[int, list[str]]:
    try:
        result = run_allowed_to_fail(
            ["git", "-C", repo_dir, *args],
            expected_codes=None,
            env=git_env_without_overrides(),
            timeout=GIT_READ_TIMEOUT_SECONDS,
        )
    except TimeoutExpired:
        return GIT_TIMED_OUT, []
    return result.returncode, result.stdout.split()


def _changed_paths(repo_dir: str, base: str, sha: str) -> frozenset[str] | None:
    code, paths = _git(repo_dir, "diff", "--name-only", base, sha)
    return frozenset(paths) if code == 0 else None


def _shared_paths(repo_dir: str, older_sha: str, newer_sha: str) -> tuple[str, ...] | None:
    code, bases = _git(repo_dir, "merge-base", older_sha, newer_sha)
    if code != 0 or not bases:
        return None
    older, newer = _changed_paths(repo_dir, bases[0], older_sha), _changed_paths(repo_dir, bases[0], newer_sha)
    return None if older is None or newer is None else tuple(sorted(older & newer))


def _own_paths(repo_dir: str, head: OpenHead) -> frozenset[str] | None:
    """The paths *head* changes against its own target, or ``None`` when the clone cannot resolve that target."""
    if not head.target:
        return None
    for ref in (f"origin/{head.target}", head.target):
        code, bases = _git(repo_dir, "merge-base", ref, head.sha)
        if code == 0 and bases:
            return _changed_paths(repo_dir, bases[0], head.sha)
    return None


def _conflicts_both_prs_cause(
    repo_dir: str, older: OpenHead, newer: OpenHead, conflict_paths: tuple[str, ...] | None
) -> tuple[str, ...] | None:
    """Keep only the tip-to-tip conflicts on a path both PRs change against their own target.

    A conflict on a path only one PR changes comes from how far the target moved between the two branch points,
    not from the two changes overlapping. When either own diff cannot be read, the tip-to-tip result stands.
    """
    if not conflict_paths:
        return conflict_paths
    older_paths, newer_paths = _own_paths(repo_dir, older), _own_paths(repo_dir, newer)
    if older_paths is None or newer_paths is None:
        return conflict_paths
    return tuple(path for path in conflict_paths if path in older_paths and path in newer_paths)


def _ordering_verdict(
    older: OpenHead, newer: OpenHead, *, carried: frozenset[int], conflict_paths: tuple[str, ...]
) -> OverlapVerdict:
    if not conflict_paths:
        return OverlapVerdict.SHARED
    if {older.pr_id, newer.pr_id} & carried:
        return OverlapVerdict.FREEZE
    return OverlapVerdict.ORDER


def _merges_into_another_branch(older: OpenHead, newer: OpenHead) -> bool:
    """Whether the two PRs name different target branches, so neither merge changes what the other merges onto."""
    carried = older.pr_id in newer.carries or newer.pr_id in older.carries
    return bool(older.target and newer.target and older.target != newer.target and not carried)


def _verdict(
    older: OpenHead,
    newer: OpenHead,
    *,
    carried: frozenset[int],
    conflict_paths: tuple[str, ...] | None,
    shared_paths: tuple[str, ...] | None,
) -> OverlapVerdict | None:
    if older.pr_id in newer.carries or newer.pr_id in older.carries:
        return OverlapVerdict.FOLD
    same_ticket = older.ticket_id is not None and older.ticket_id == newer.ticket_id
    if conflict_paths is None or shared_paths is None:
        return OverlapVerdict.FOLD if same_ticket else OverlapVerdict.UNREADABLE
    if not (conflict_paths or shared_paths):
        return None
    if same_ticket:
        return OverlapVerdict.FOLD
    return _ordering_verdict(older, newer, carried=carried, conflict_paths=conflict_paths)


def pair_overlaps(
    heads: tuple[OpenHead, ...], *, repo_dir: str, involving: int | None = None
) -> tuple[PairOverlap, ...]:
    """Every overlapping pair among *heads*, older PR number first; pairs that touch nothing in common are omitted.

    A pair git cannot compare (a head missing from *repo_dir*) is reported ``UNREADABLE``, never as no overlap.
    With *involving*, only the pairs naming that PR are compared (N-1 git reads, not N(N-1)/2).
    """
    carried = frozenset().union(*(head.carries for head in heads))
    found = []
    for older, newer in itertools.combinations(sorted(heads, key=lambda head: head.pr_id), 2):
        if involving is not None and involving not in {older.pr_id, newer.pr_id}:
            continue
        if _merges_into_another_branch(older, newer) or older.cannot_merge_first:
            continue
        conflict_paths = _conflicts_both_prs_cause(
            repo_dir, older, newer, predict_merge_conflicts(repo_dir, newer.sha, older.sha)
        )
        shared_paths = _shared_paths(repo_dir, older.sha, newer.sha)
        verdict = _verdict(older, newer, carried=carried, conflict_paths=conflict_paths, shared_paths=shared_paths)
        if verdict is not None:
            found.append(PairOverlap(older, newer, verdict, conflict_paths or (), shared_paths or ()))
    return tuple(found)


def overlap_refusal(
    *,
    ref: PrRef,
    ticket: Ticket | None,
    host: OpenPrLister | None = None,
    repo_dir: str | None = None,
) -> str | None:
    """Why *ref* must wait, else ``None``: a frozen member, an unreadable list or comparison, or an older conflict."""
    if ticket is not None and (carrier_url := frozen_by_carrier(ticket)) is not None:
        return f"{ref.slug}#{ref.pr_id} belongs to the merge round of carrier {carrier_url}, which is still open"
    try:
        heads = read_open_heads(ref.slug, host=host or CodeHostQuery.for_ref(ref).backend)
    except (OpenHeadsUnreadableError, *_FORGE_READ_FAILURES) as exc:
        return (
            f"the open PR heads of {ref.slug} could not be read ({exc}); an unreadable list cannot rule out an overlap"
        )
    if ref.pr_id not in {head.pr_id for head in heads}:
        return (
            f"the open PR list of {ref.slug} does not name {ref.slug}#{ref.pr_id}; "
            f"an incomplete list cannot rule out an overlap"
        )
    return _compared_refusal(ref, heads, ticket=ticket, repo_dir=repo_dir)


def _compared_refusal(
    ref: PrRef, heads: tuple[OpenHead, ...], *, ticket: Ticket | None, repo_dir: str | None
) -> str | None:
    """Why *ref* waits on the other open heads: no clone to compare them in, or an older PR it conflicts with."""
    if len(heads) < _MIN_HEADS_TO_COMPARE:
        return None
    try:
        clone = repo_dir or str(matching_clone(ref.slug) or ensure_declared_clone(ref.slug, ticket) or "")
    except CloneRefusedError as refused:
        return _no_clone_refusal(ref.slug, heads, why=f" ({refused})")
    if not clone:
        return _no_clone_refusal(ref.slug, heads)
    fetch_missing_heads(clone, ref, heads)
    for pair in _pairs_involving(ref.pr_id, heads, clone):
        if pair.newer.pr_id == ref.pr_id and (refusal := _pair_refusal(ref, pair, clone)):
            return refusal
    return None


def fetch_missing_heads(clone: str, ref: PrRef, heads: tuple[OpenHead, ...]) -> None:
    """Fetch each head *ref* is compared with that *clone* lacks by its forge head ref."""
    for head in heads:
        if head.pr_id > ref.pr_id or _git(clone, "cat-file", "-e", f"{head.sha}^{{commit}}")[0] == 0:
            continue
        if head_ref := replace(ref, pr_id=head.pr_id).head_ref:
            _git(clone, "fetch", "--no-tags", "origin", head_ref)


def _pairs_involving(pr_id: int, heads: tuple[OpenHead, ...], clone: str) -> tuple[PairOverlap, ...]:
    remembered = _REMEMBERED_PAIRS.get()
    if remembered is None:
        return pair_overlaps(heads, repo_dir=clone, involving=pr_id)
    key = (clone, pr_id, frozenset(heads))
    if key not in remembered:
        remembered[key] = pair_overlaps(heads, repo_dir=clone, involving=pr_id)
    return remembered[key]


def _no_clone_refusal(slug: str, heads: tuple[OpenHead, ...], *, why: str = "") -> str:
    return (
        f"{slug} has {len(heads)} open PRs but no local clone to compare their heads in{why}; "
        f"an uncomparable overlap cannot be ruled out"
    )


def _pair_refusal(ref: PrRef, pair: PairOverlap, clone: str) -> str | None:
    older = f"{ref.slug}#{pair.older.pr_id}"
    if pair.verdict is OverlapVerdict.UNREADABLE:
        return (
            f"{ref.slug}#{ref.pr_id} could not be compared with the older open {older} "
            f"(a head is missing from {clone}, so fetch it, or a git read timed out); "
            f"an unreadable comparison cannot rule out an overlap"
        )
    if pair.verdict is OverlapVerdict.ORDER:
        paths = ", ".join(pair.conflict_paths)
        return (
            f"{ref.slug}#{ref.pr_id} conflicts with the older open {older} on {paths}; merge #{pair.older.pr_id} first"
        )
    return None
