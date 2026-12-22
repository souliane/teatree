"""The proof: whether removing a checkout and its branch loses anything no other copy holds.

Everything that cannot be proven is a reason to keep. The remote and the forge are asked first-hand, ignored files
are judged like any others, and a verdict names every reason it found.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from django.db.models import Q

from teatree.cleanup_proof import live_remote, working_files
from teatree.config import clone_root
from teatree.core import forge_pr_probe
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.branch_classification import effective_default_target, forge_merged_tip_captured
from teatree.core.worktree.branch_verdict import branch_landed_for_teardown
from teatree.core.worktree.checkout_liveness import claims_to_be_a_checkout, wrong_venue_reason
from teatree.core.worktree.clone_paths import resolve_clone_path
from teatree.core.worktree.venue import VenueObservation, observe
from teatree.utils import git
from teatree.utils.run import CommandFailedError

PREVIEW_LIMIT = 3
IGNORED_TREE_TOO_LARGE = "ignored-tree-too-large"


@dataclass(frozen=True, slots=True)
class Removal:
    """What is about to be removed: a checkout (when there is one), the branch it holds, the row that tracks it."""

    clone: Path
    checkout: Path | None
    branch: str | None
    row: Worktree | None = None

    def without_its_clone(self, clone_seen: VenueObservation) -> "Verdict":
        """Nothing is at stake only when the clone and the checkout are both gone; a checkout left alone is kept."""
        gone = self.checkout is None or observe(self.checkout) is VenueObservation.ABSENT
        if gone and clone_seen is VenueObservation.ABSENT:
            return Verdict()
        return Verdict((f"the clone {self.clone} cannot be found, so nothing proves its work safe to remove",))


@dataclass(frozen=True, slots=True)
class Verdict:
    reasons: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    proven: bool = True
    paths: tuple[str, ...] = ()

    @property
    def admissible(self) -> bool:
        return not self.reasons

    def sentence(self) -> str:
        return "; ".join(self.reasons)


@dataclass(frozen=True, slots=True)
class _Stake:
    """Where the commits at stake are read (``run_in``) and the revision naming them; ``base`` is empty when none."""

    run_in: Path
    base: str
    readable_checkout: Path | None = None
    problem: str = ""


def assess_removal(removal: Removal, *, fresh: bool = True, sweep: bool = True) -> Verdict:
    """Cheap local reasons first; the remotes and the forge are asked only when nothing local already keeps it."""
    if (clone_seen := observe(removal.clone)) is not VenueObservation.PRESENT:
        return removal.without_its_clone(clone_seen)
    stake = _stake_of(removal)
    files = _file_verdict(stake)
    reasons = [*_shared_row_reasons(removal), *files.reasons]
    if stake.problem:
        reasons.append(stake.problem)
    if reasons or not stake.base:
        return Verdict(tuple(reasons), files.reason_codes)
    live = live_remote.read_live_remote(str(removal.clone), max_age=0.0 if fresh else live_remote.REUSABLE_FOR_SECONDS)
    if live.failure:
        return Verdict((f"the remotes could not be asked ({live.failure})",))
    return Verdict(
        (
            *_commit_reasons(removal, stake, live),
            *_merge_request_reasons(removal),
            *(_fresh_checkout_reasons(removal, stake) if sweep else ()),
        )
    )


def assess_working_files(checkout: Path) -> Verdict:
    """Judge only bytes the relocation would discard; the branch and its commits stay in the clone."""
    base = working_files.base_revision(checkout)
    if not base:
        return Verdict((f"{checkout} has no resolvable HEAD to compare its files with",), proven=False)
    return _file_verdict(_Stake(checkout, base, readable_checkout=checkout))


def assess_relocation(checkout: Path, branch: str) -> Verdict:
    expected = f"refs/heads/{branch}"
    if venue := wrong_venue_reason(checkout):
        return Verdict((venue,))
    held = git.run(repo=str(checkout), args=["symbolic-ref", "--quiet", "HEAD"])
    if not held:
        return Verdict((f"HEAD is detached; relocation requires {expected}",))
    if held != expected:
        return Verdict((f"HEAD names {held}, not the row branch {expected}",))
    if not git.check(repo=str(checkout), args=["rev-parse", "--verify", "--quiet", expected]):
        return Verdict((f"HEAD names {expected}, but that branch does not resolve",))
    return assess_working_files(checkout)


def _stake_of(removal: Removal) -> _Stake:
    checkout = removal.checkout
    if checkout is not None and claims_to_be_a_checkout(checkout):
        if venue := wrong_venue_reason(checkout):
            return _Stake(removal.clone, "", problem=f"unreadable here, so unproven: {venue}")
        if base := working_files.base_revision(checkout):
            return _Stake(checkout, base, readable_checkout=checkout)
        return _Stake(removal.clone, "", problem=f"{checkout} has no resolvable HEAD to read its commits from")
    if checkout is not None and checkout.is_dir():
        try:
            next(checkout.iterdir())
        except StopIteration:
            pass
        except OSError as exc:
            return _Stake(removal.clone, "", problem=f"the files of {checkout} could not be read ({exc})")
        else:
            return _Stake(removal.clone, "", problem=f"{checkout} is a non-checkout directory holding files")
    ref = f"refs/heads/{removal.branch}" if removal.branch else ""
    held = bool(ref) and git.check(repo=str(removal.clone), args=["rev-parse", "--verify", "--quiet", ref])
    return _Stake(removal.clone, ref if held else "")


def _shared_row_reasons(removal: Removal) -> list[str]:
    row = removal.row
    if row is None:
        return []
    sharing = Q(repo_path=row.repo_path, branch=row.branch)
    if removal.checkout is not None:
        sharing |= Q(extra__worktree_path=str(removal.checkout))
    in_flight = Worktree.objects.exclude(pk=row.pk).filter(sharing).exclude(ticket__state__in=Ticket.finished_states())
    return [f"wt#{other.pk}, of a ticket still in flight, uses this checkout" for other in in_flight]


def _file_verdict(stake: _Stake) -> Verdict:
    checkout = stake.readable_checkout
    if checkout is None:
        return Verdict()
    try:
        changed = [
            path
            for path in working_files.changed_paths(checkout, stake.base)
            if not working_files.is_exact_regenerable_debris(checkout / path, checkout)
        ]
        ignored = working_files.unproven_ignored(checkout)
    except (CommandFailedError, OSError) as exc:
        return Verdict((f"the files of {checkout} could not be read ({exc})",), proven=False)
    reasons = []
    reason_codes = []
    if changed:
        reasons.append(f"{len(changed)} changed file(s) on no remote: {_preview(changed)}")
    if ignored.unproven:
        reasons.append(f"{len(ignored.unproven)} ignored file(s) nothing regenerates: {_preview(ignored.unproven)}")
    if ignored.oversized:
        reasons.append("an ignored directory is too large to prove regenerable")
        reason_codes.append(IGNORED_TREE_TOO_LARGE)
    return Verdict(tuple(reasons), tuple(reason_codes), not ignored.oversized, (*changed, *ignored.unproven))


def _commit_reasons(removal: Removal, stake: _Stake, live: live_remote.LiveRemote) -> list[str]:
    try:
        unshipped = live_remote.commits_on_no_live_ref(str(stake.run_in), stake.base, live)
    except CommandFailedError as exc:
        return [f"which commits the remote holds could not be read ({exc})"]
    if not unshipped:
        return []
    target = effective_default_target(str(removal.clone))
    if _landed_on(removal, stake, live, target):
        return []
    named = _preview([line.split(maxsplit=1)[0] for line in unshipped])
    return [f"{len(unshipped)} commit(s) on no ref the remote holds, not landed on {target}: {named}"]


def _landed_on(removal: Removal, stake: _Stake, live: live_remote.LiveRemote, target: str) -> bool:
    clone = str(removal.clone)
    remote_sha = live.heads.get(target)
    if remote_sha is None or not _local_default_matches(clone, target, remote_sha):
        return False
    return branch_landed_for_teardown(clone, _name_of_tip(removal, stake), target)


def _local_default_matches(clone: str, target: str, remote_sha: str) -> bool:
    if _sha_of(clone, f"refs/remotes/{target}") != remote_sha:
        git.fetch_all_prune(clone)
    return _sha_of(clone, f"refs/remotes/{target}") == remote_sha


def _name_of_tip(removal: Removal, stake: _Stake) -> str:
    tip = _sha_of(str(stake.run_in), stake.base)
    if removal.branch and _sha_of(str(removal.clone), f"refs/heads/{removal.branch}") == tip:
        return removal.branch
    return tip


def _merge_request_reasons(removal: Removal) -> list[str]:
    asked = {(removal.clone, name) for name in (removal.branch, removal.row.branch if removal.row else None) if name}
    reasons: list[str] = []
    if removal.row is not None:
        for sibling in removal.row.ticket.worktrees.exclude(pk=removal.row.pk):
            if (sibling_clone := resolve_clone_path(clone_root(), sibling)) is None:
                reasons.append(
                    f"the clone of {sibling.repo_path} cannot be found, so its merge request cannot be asked about"
                )
            else:
                asked.add((sibling_clone, sibling.branch))
    for repo, name in sorted(asked):
        probe = forge_pr_probe.find_open_pr_for_branch(repo, name)
        if probe.is_found:
            reasons.append(f"a merge request is open for {name} ({probe.url})")
        elif probe.is_unknown:
            reasons.append(f"the forge could not say whether {name} has an open merge request")
    return reasons


def _fresh_checkout_reasons(removal: Removal, stake: _Stake) -> list[str]:
    """A branch with no commit of its own on a ticket still in flight is work about to start, not work that finished."""
    row = removal.row
    if row is None or str(row.ticket.state) in Ticket.finished_states():
        return []
    target = effective_default_target(str(removal.clone))
    tip = _sha_of(str(stake.run_in), stake.base)
    if not git.check(repo=str(removal.clone), args=["merge-base", "--is-ancestor", tip, f"refs/remotes/{target}"]):
        return []
    if removal.branch and forge_merged_tip_captured(str(removal.clone), removal.branch):
        return []
    return ["no commit of its own on a ticket still in flight: a checkout work is about to start in"]


def _sha_of(repo: str, ref: str) -> str:
    return git.run(repo=repo, args=["rev-parse", "--verify", "--quiet", ref])


def _preview(items: Sequence[str]) -> str:
    return ", ".join(items[:PREVIEW_LIMIT]) + (", …" if len(items) > PREVIEW_LIMIT else "")
