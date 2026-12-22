"""Django-aware wiring for the :mod:`teatree.core.fleet.claim` mutex.

:mod:`teatree.core.fleet.claim` is deliberately Django-free (a repo path in, a
git CAS out). This thin layer supplies the two things the claim + ship-fence call
sites need from the Django world and nowhere else:

*   the *fail-safe* policy — resolve the local clone whose ``origin`` hosts the
    work item, run the mutex, and on any unreachable-infra outcome do NOT claim /
    do NOT confirm the fence. A refused claim reaches health and owner notification.

Keeping this here (not in ``claim``) preserves that module's Django-free
property so the concurrency proof can run in bare subprocesses.
"""

import contextlib
import logging
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.config.loader import clone_root
from teatree.core.factory.report import ReportKind, clear, report, row_fingerprint
from teatree.core.fleet import claim
from teatree.core.fleet.issue_url_parts import host_from_issue_url, owner_repo_from_issue_url, repo_name_from_issue_url
from teatree.core.forge_push import forge_write_env
from teatree.core.overlay_url import get_overlay_for_url
from teatree.core.worktree.clone_provision import CloneRefusedError, clone_or_refuse
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.forge_credentials import resolve_url_token, with_forge_token
from teatree.instance_id import instance_id
from teatree.paths import SourceTree
from teatree.utils import git, git_remote
from teatree.utils.forge import forge_from_remote
from teatree.utils.git_run import git_env_non_interactive
from teatree.utils.run import run_allowed_to_fail

if TYPE_CHECKING:
    from teatree.core.models import ImplementedIssueMarker, Ticket

logger = logging.getLogger(__name__)

#: An ssh-alias expansion is a local config read; it must never stall a claim.
_SSH_PROBE_TIMEOUT = 5.0

#: A claim runs inside a tick, so its clone is bounded far tighter than provisioning's.
CLAIM_CLONE_TIMEOUT_SECONDS = 300.0


def _clone_env(url: str) -> dict[str, str]:
    forge = forge_from_remote(url)
    token = resolve_url_token(url, credential=f"{forge}_token").token if forge else ""
    return with_forge_token(git_env_non_interactive(), forge, token)


def _create_clone(issue_url: str, name: str) -> str:
    """Clone *name* from the remote its overlay declares into the clone root; ``""`` when none is declared."""
    url = ""
    with contextlib.suppress(Exception):
        url = get_overlay_for_url(issue_url).repo_clone_url(name)
    if not url:
        return ""
    return str(clone_or_refuse(clone_root(), name, url, env=_clone_env(url), timeout=CLAIM_CLONE_TIMEOUT_SECONDS))


def _resolve_clone(issue_url: str, *, create: bool = False) -> str:
    name = repo_name_from_issue_url(issue_url)
    if name:
        with contextlib.suppress(Exception):
            found = find_clone_path(clone_root(), name)
            if found is not None:
                return str(found)
    tree = SourceTree.configured()
    fallback = str(tree) if tree and (tree / ".git").exists() else ""
    if not (create and name) or (fallback and _origin_hosts_issue(fallback, issue_url)):
        return fallback
    return _create_clone(issue_url, name)


def _origin_hosts_issue(repo: str, issue_url: str) -> bool:
    slug = owner_repo_from_issue_url(issue_url)
    host = host_from_issue_url(issue_url)
    if not (slug and host):
        return False
    with contextlib.suppress(Exception):
        return git.remote_slug(repo=repo).casefold() == slug.casefold() and _resolved_origin_host(repo, host) == host
    return False


def _ssh_resolved_hostname(host: str) -> str:
    """The real ``HostName`` an ssh ``Host`` alias expands to, or ``""`` when unresolvable.

    ``git@github-work:owner/repo`` is a perfectly ordinary work-account setup where
    ``github-work`` is a ``Host`` block in ``~/.ssh/config``. Comparing the raw token
    against ``github.com`` would call that a different forge, so the alias is expanded
    through the same resolver the git transport itself uses. No ssh on PATH, a
    non-zero exit, or an alias ssh cannot expand all yield ``""``.
    """
    with contextlib.suppress(Exception):
        result = run_allowed_to_fail(["ssh", "-G", host], expected_codes=None, timeout=_SSH_PROBE_TIMEOUT)
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                key, _, value = line.strip().partition(" ")
                if key == "hostname" and value:
                    return git_remote.host_from_remote(f"https://{value}/x")
    return ""


def _resolved_origin_host(repo: str, issue_host: str) -> str:
    host = git_remote.host_from_remote(git.remote_url(repo=repo))
    return _ssh_resolved_hostname(host) if host and host != issue_host and "." not in host else host


def resolve_claim_repo(issue_url: str, *, create: bool = False) -> str:
    """Resolve a clone whose origin matches the issue's forge host and repository slug.

    Only acquisition passes *create*, so heartbeat and shipping use existing clones. The origin must identify
    the forge that arbitrates the claim ref, including when a mirror has the same repository slug.
    """
    candidate = _resolve_clone(issue_url, create=create)
    return candidate if candidate and _claim_repo_matches(candidate, issue_url) else ""


def _claim_repo_matches(candidate: str, issue_url: str) -> bool:
    if _origin_hosts_issue(candidate, issue_url):
        return True
    logger.warning("fleet_claim: could not match the origin of %s to the issue repository %s", candidate, issue_url)
    return False


def acquire_issue_claim(issue_url: str) -> claim.Claim | None:
    """Win the cross-instance mutex for *issue_url*, or ``None`` (fail-safe).

    The mutex key is the ``issue_url`` alone — the work item is global on the
    shared forge, so two instances must not both implement it regardless of which
    local overlay drives them. ``None`` covers three cases the caller handles
    identically (do not claim): a live rival holds it, no local clone resolved, or
    the ref infra is unreachable (surfaced through health and owner notification). A ref held by a *dead* holder
    (past TTL) is reclaimed via :func:`claim.steal_if_expired` so a crashed
    instance never wedges the work item forever.
    """
    try:
        repo = resolve_claim_repo(issue_url, create=True)
    except CloneRefusedError as refused:
        logger.warning("fleet_claim could not clone for %s — failing safe (not claiming): %s", issue_url, refused)
        _record_claim_fault(issue_url, str(refused), remedy=_CLONE_REMEDY)
        return None
    if not repo:
        logger.warning("fleet_claim ON but no local clone resolves for %s — failing safe (not claiming)", issue_url)
        _record_claim_fault(
            issue_url,
            f"missing local clone for {owner_repo_from_issue_url(issue_url)}",
            remedy=f"Create the local clone for {owner_repo_from_issue_url(issue_url)}.",
        )
        return None
    _clear_claim_fault(issue_url)
    credential = forge_write_env(repo)
    try:
        acquired = claim.acquire(issue_url, repo=repo, extra_env=credential)
        if acquired is None:
            acquired = claim.steal_if_expired(issue_url, repo=repo, extra_env=credential)
    except claim.FleetClaimUnavailableError as exc:
        logger.warning(
            "fleet_claim ref infra unreachable for %s — failing safe (not claiming)", issue_url, exc_info=True
        )
        _record_claim_fault(issue_url, str(exc), remedy=_PUSH_REMEDY)
        return None
    _clear_claim_fault(issue_url)
    return acquired


_PUSH_REMEDY = "Check refs/teatree/claims/* rules, token write scope, and pre-push hooks."
_CLONE_REMEDY = "The claim clones the repo itself; fix the cause below and the next claim retries."


def claim_fault_fingerprint(issue_url: str) -> str:
    """The fingerprint of the row a refused claim for this issue's repository is reported under."""
    return row_fingerprint(ReportKind.CLAIM_REFUSED, owner_repo_from_issue_url(issue_url))


def _record_claim_fault(issue_url: str, detail: str, *, remedy: str) -> None:
    report(
        ReportKind.CLAIM_REFUSED,
        subject=owner_repo_from_issue_url(issue_url),
        summary=f"Fleet claim for {issue_url} was refused. {remedy} Cause: {detail}",
    )


def _clear_claim_fault(issue_url: str) -> None:
    clear(ReportKind.CLAIM_REFUSED, subject=owner_repo_from_issue_url(issue_url))


class ClaimLoss(StrEnum):
    """Why the fence cannot confirm this instance still holds a ticket's fleet claim."""

    STOLEN = "another instance now holds the fleet claim ref and is doing this work"
    UNREADABLE = "the fleet claim ref's tip carries no readable claim record, so its holder cannot be confirmed"
    MISSING = "the fleet claim ref this instance held no longer exists"
    UNPROVEN = (
        "the fleet claim ref names this instance's id, but neither its sha nor its claim lineage matches"
        " what this instance recorded, so the write cannot be proven to be this instance's"
    )
    UNAVAILABLE = "the fleet claim could not be read, so ownership cannot be confirmed"

    @classmethod
    def at_tip(cls, tip: claim.ClaimTip | None, *, recorded_sha: str, lineage: str) -> "ClaimLoss | None":
        if tip is None:
            return cls.MISSING
        if tip.sha == recorded_sha or tip.held_by(instance_id(), lineage):
            return None
        if not tip.holder:
            return cls.UNREADABLE
        return cls.UNPROVEN if tip.holder == instance_id() else cls.STOLEN


def _claim_read_repo(issue_url: str, checkout: str) -> str:
    if clone := resolve_claim_repo(issue_url):
        return clone
    if checkout and Path(checkout).is_dir():
        repo = str(Path(checkout).absolute())
        if _claim_repo_matches(repo, issue_url):
            return repo
    msg = "could not resolve the checkout for the fleet claim"
    raise claim.FleetClaimUnavailableError(msg)


def ticket_claim_loss(ticket: "Ticket", repo: str) -> str | None:
    """The outward-write fence shared by the ship gate, ``execute_ship`` and ``ensure-pr``.

    ``None`` (proceed) when the ticket carries no fleet claim, when the ref tip is still
    the sha the marker recorded, or when the tip's claim record carries this instance's
    id and the marker's claim lineage; otherwise the :class:`ClaimLoss` that aborts the
    write. An absent ref refuses a marker in every
    state, so a claim the heartbeat abandoned on a deleted ref stays refused.

    The marker is resolved by its own natural key ``(issue_url, overlay)`` — the key
    ``ImplementedIssueMarkerManager.cache_from_fleet_claim`` populates on the dispatch
    path. The marker's ``ticket`` FK is never set in production, so keying the fence
    on ``ticket`` would find nothing and leave the fence a permanent no-op.
    """
    if not ticket.issue_url:
        return None
    from teatree.core.models import ImplementedIssueMarker

    marker = (
        ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url, overlay=ticket.overlay)
        .exclude(claim_ref_sha="")
        .first()
    )
    if marker is None:
        return None
    try:
        read_repo = _claim_read_repo(marker.issue_url, repo)
        tip = claim.read_tip(marker.issue_url, repo=read_repo, extra_env=forge_write_env(read_repo))
    except claim.FleetClaimUnavailableError as exc:
        logger.warning("fleet claim fence for %s: %s", marker.issue_url, exc)
        return f"{ClaimLoss.UNAVAILABLE}: {exc}"
    return ClaimLoss.at_tip(tip, recorded_sha=marker.claim_ref_sha, lineage=marker.claim_lineage)


def heartbeat_inflight_claims(overlay: str) -> None:
    """Keep every in-flight fleet claim for *overlay* un-stealable (fleet-safety Stage 2).

    The heartbeat sweep. Runs on the issue-implementer tick — a cadence comfortably
    shorter than the TTL — so a live claim is re-affirmed long before it could
    expire and be stolen while its dispatch runs. Per non-terminal marker carrying
    a fencing sha: re-point the claim ref (CAS against our own sha) and PERSIST the
    refreshed sha — or the tip this tenure wrote earlier without recording it. A
    ``ClaimLost`` means another tenure took it while our dispatch stalled — abandon
    the marker so the in-flight work aborts rather than push under a lost claim. An
    unreachable forge is transient: leave the marker and retry next tick (the TTL is
    the backstop).

    Every terminal state is skipped: ABANDONED (given up) and DECLINED (an operator
    cancelled it), because a refreshed claim ref on work nobody is doing keeps a
    sibling instance out of an issue this one has let go; COMPLETED, because no outward
    write follows a finished ticket, so its claim only needs to lapse.
    """
    from teatree.core.models import ImplementedIssueMarker

    live = (
        ImplementedIssueMarker.objects.filter(overlay=overlay)
        .exclude(claim_ref_sha="")
        .exclude(state__in=ImplementedIssueMarker.State.terminal())
    )
    for marker in live:
        _heartbeat_one(marker)


def _claim_for_marker(marker: "ImplementedIssueMarker") -> claim.Claim:
    return claim.Claim(
        work_key=marker.issue_url,
        ref=claim.claim_ref(marker.issue_url),
        sha=marker.claim_ref_sha,
        instance_id=instance_id(),
        lineage=marker.claim_lineage,
        claimed_at=0.0,
        ttl_seconds=claim.DEFAULT_TTL_SECONDS,
    )


def release_issue_claim(marker: "ImplementedIssueMarker") -> None:
    if marker.claim_ref_sha and (repo := resolve_claim_repo(marker.issue_url)):
        claim.release(_claim_for_marker(marker), repo=repo, extra_env=forge_write_env(repo))


def _heartbeat_one(marker: "ImplementedIssueMarker") -> None:
    repo = resolve_claim_repo(marker.issue_url)
    if not repo:
        return
    held = _claim_for_marker(marker)
    try:
        result = claim.heartbeat(held, repo=repo, extra_env=forge_write_env(repo))
    except claim.FleetClaimUnavailableError:
        logger.warning(
            "fleet_claim heartbeat: ref infra unreachable for %s — leaving claim, retrying next tick",
            marker.issue_url,
            exc_info=True,
        )
        return
    if isinstance(result, claim.ClaimLost):
        logger.warning(
            "fleet_claim for %s was STOLEN (ref now %s) — abandoning in-flight work",
            marker.issue_url,
            result.observed_sha or "<deleted>",
        )
        marker.state = marker.State.ABANDONED
        marker.save(update_fields=["state"])
        return
    marker.claim_ref_sha = result.sha
    marker.save(update_fields=["claim_ref_sha"])
