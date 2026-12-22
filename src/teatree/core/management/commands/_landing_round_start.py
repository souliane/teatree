"""The one start of a landing round, for the command a person or the coordinator runs and for the loop's own trigger.

The loop bundles the requests of the owner's own factory repository that stood ready for
:data:`~teatree.core.merge.landing_round.READY_FOR`, settling the open rounds first; it asks nobody.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Final

from django.db import transaction

from teatree.config.branch_namespace import branch_prefix, worktree_dir_for
from teatree.config.loader import worktree_root
from teatree.config.repos_row import DeclaredRow, RepoRow, readable_declared_row
from teatree.core import forge_push
from teatree.core.backend_registry import get_backend_provider
from teatree.core.management.commands._ensure_pr_remote import RemotePrText, ensure_remote_pr
from teatree.core.merge.head_overlap import OpenHeadsUnreadableError, fetch_missing_heads, read_open_heads
from teatree.core.merge.landing_round import (
    READY_FOR,
    Assembly,
    RoundAssemblyError,
    RoundPlan,
    assemble_round,
    plan_round,
)
from teatree.core.merge.landing_round_receipts import RoundReceipts
from teatree.core.merge.landing_round_settle import RoundSettleError, publish_round, rounds_carrying, settle_rounds
from teatree.core.merge.pr_url_record import record_pr_url
from teatree.core.models import PullRequest, ReviewVerdict
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_overlay
from teatree.core.overlays.repo_ownership import owning_overlay_for_repo
from teatree.core.provision.followup_adopt import adopt_branch_ticket
from teatree.core.provision.worktree_adopt import WorktreeAdoptError
from teatree.core.publishing.publish import PublishRefusedError
from teatree.core.push.factory_commit_identity import identity_env
from teatree.core.review.mr_text import MrTextRefusedError
from teatree.core.worktree.clone_paths import ensure_declared_clone, matching_clone
from teatree.utils.env import scoped_environ
from teatree.utils.forge import pull_request_url
from teatree.utils.pr_ref import PrRef

AUTOMATIC_FEWEST: Final = 2


class LandingRoundRefusedError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class _OwnRepository:
    row: RepoRow
    clone: Path
    overlay: OverlayBase
    overlay_name: str
    remote: str


@dataclass(frozen=True, slots=True)
class LandedRound:
    carrier_url: str
    carried: tuple[int, ...]
    left_out: tuple[tuple[int, str], ...]

    def render(self) -> str:
        carried = ", ".join(f"#{pr_id}" for pr_id in self.carried)
        lines = [f"Landing round opened at {self.carrier_url}: it carries {carried}, frozen until it lands or closes."]
        lines.extend(f"  left out #{pr_id}: {why}" for pr_id, why in self.left_out)
        return "\n".join(lines)


def start_landing_round(
    *, leave_out: Collection[int] = (), ready_before: datetime | None = None, fewest: int = 1
) -> LandedRound:
    """The opened round with its members frozen; :class:`LandingRoundRefusedError` says why there is none."""
    own = _own_repository()
    host = get_backend_provider().get_code_host_for_url(own.overlay, own.remote)
    if host is None:
        msg = f"no code host login reaches {own.row.canonical_path}"
        raise LandingRoundRefusedError(msg)
    slug, target = own.row.canonical_path, own.row.default_branch
    heads = read_open_heads(slug, host=host)
    plan = plan_round(slug, heads, target=target, leave_out=leave_out, ready_before=ready_before)
    if len(plan.members) < fewest:
        msg = "no open request is ready to land: " + "; ".join(f"#{head.pr_id} {why}" for head, why in plan.passed_over)
        raise LandingRoundRefusedError(msg)
    fetch_missing_heads(
        str(own.clone), PrRef(slug=slug, pr_id=plan.members[-1].pr_id, host_kind=own.row.forge), plan.members
    )
    branch = f"{branch_prefix()}landing-{datetime.now(UTC):%Y%m%d%H%M%S}"
    checkout = worktree_dir_for(worktree_root(overlay=own.overlay_name), branch, slug)
    with scoped_environ(identity_env()):
        assembly = assemble_round(str(own.clone), target=target, members=plan.members, branch=branch, checkout=checkout)
    if not assembly.merged:
        msg = "every ready request conflicts with the target or with each other"
        raise LandingRoundRefusedError(msg)
    url = _open_carrier(own, plan, assembly)
    left_out = tuple((head.pr_id, why) for head, why in assembly.left_out(plan))
    return LandedRound(url, tuple(head.pr_id for head in assembly.merged), left_out)


def _own_repository() -> _OwnRepository:
    row = readable_declared_row().factory_repo_row
    if row is None:
        msg = "no factory repository is declared"
        raise LandingRoundRefusedError(msg)
    if DeclaredRow.colleagues_read(row.canonical_path, row.forge):
        msg = f"{row.canonical_path} is read by colleagues: its requests are never bundled"
        raise LandingRoundRefusedError(msg)
    clone = matching_clone(row.canonical_path) or ensure_declared_clone(row.canonical_path, None)
    if clone is None:
        msg = f"no local clone of {row.canonical_path}"
        raise LandingRoundRefusedError(msg)
    overlay_name = owning_overlay_for_repo(row.canonical_path, forge=row.forge)
    overlay = get_overlay(overlay_name or None)
    if not (remote := overlay.repo_clone_url(row.name)):
        msg = f"the overlay names no remote for {row.name}"
        raise LandingRoundRefusedError(msg)
    return _OwnRepository(row, clone, overlay, overlay_name, remote)


def _open_carrier(own: _OwnRepository, plan: RoundPlan, assembly: Assembly) -> str:
    slug, branch = own.row.canonical_path, assembly.branch
    with transaction.atomic():
        ticket = adopt_branch_ticket(assembly.checkout, branch, repo_name=slug, overlay_name=own.overlay_name)
    pushed = forge_push.push_branch(repo=assembly.checkout, branch=branch, ship_opens_pr=True)
    if not pushed.ok:
        msg = f"{branch} was not pushed: {pushed.detail}"
        raise LandingRoundRefusedError(msg)
    title = f"chore(merge): land {len(assembly.merged)} reviewed requests together"
    opened = ensure_remote_pr(own.remote, branch, RemotePrText(title), overlay=own.overlay)
    if not (url := opened.get("url") or ""):
        msg = f"the carrier of {branch} was not opened: {opened.get('error') or opened.get('skipped') or 'no URL'}"
        raise LandingRoundRefusedError(msg)
    record_pr_url(ticket, url, branch)
    pr_url = partial(pull_request_url, own.row.forge, slug)
    publish_round(url, ticket, RoundReceipts.declared(own.row.default_branch, plan, assembly, pr_url))
    return url


ROUND_REFUSALS = (
    LandingRoundRefusedError,
    OpenHeadsUnreadableError,
    RoundAssemblyError,
    WorktreeAdoptError,
    MrTextRefusedError,
    PublishRefusedError,
    RoundSettleError,
)


def land_ready_rounds(now: datetime) -> str:
    """The loop's call: settle the open rounds, then bundle the owner's own requests that stood ready long enough."""
    row = readable_declared_row().factory_repo_row
    if row is None:
        return "no factory repository is declared"
    cutoff = now - READY_FOR
    try:
        settled = settle_rounds()
        if rounds_carrying():
            return "\n".join(settled) or "a landing round still carries members"
        if _counted_in_store(row.canonical_path, cutoff) < AUTOMATIC_FEWEST:
            return f"fewer than {AUTOMATIC_FEWEST} requests stood ready long enough"
        return start_landing_round(ready_before=cutoff, fewest=AUTOMATIC_FEWEST).render()
    except ROUND_REFUSALS as refused:
        return f"No landing round: {refused}"


def _counted_in_store(slug: str, cutoff: datetime) -> int:
    """Live requests with a merge-safe review recorded by *cutoff*: the stored count that spares a forge read."""
    live = PullRequest.objects.filter(repo=slug).live()
    numbers = [int(iid) for iid in live.values_list("iid", flat=True) if iid.isdecimal()]
    safe = ReviewVerdict.objects.filter(
        slug=slug, pr_id__in=numbers, verdict=ReviewVerdict.Verdict.MERGE_SAFE, recorded_at__lte=cutoff
    )
    return safe.values("pr_id").distinct().count()
