"""Issue a CLEAR for a merge request's head and merge it through the keystone."""

from contextlib import AbstractContextManager, nullcontext
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.core.merge.errors import MergeTrainJoinedError
from teatree.core.merge.substrate_standing import configured_substrate_grant, resolve_overlay_by_repo_identity
from teatree.core.models import MergeClear
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.pr_sweep_adapters import CallCommandMergeKeystone
from teatree.loop.scanners.pr_sweep_substrate import ping_substrate_auto_merged
from teatree.loop.scanners.pr_sweep_types import PrSummary
from teatree.loop.substrate_pinger import NotifyWithFallbackSubstratePinger
from teatree.merge_gates.followup_signal import followup_signal


def clear_and_merge(pr: PrSummary, *, reviewer: str, blast_class: str) -> ScanSignal:
    cleared = issue_clear(pr, reviewer=reviewer, blast_class=blast_class)
    return cleared if isinstance(cleared, ScanSignal) else merge_clear(pr, cleared, reviewer, blast_class)


def issue_clear(pr: PrSummary, *, reviewer: str, blast_class: str) -> int | ScanSignal:
    url = pr.url
    output, errors = StringIO(), StringIO()
    clear_options = {
        "--reviewed-sha": pr.head_sha,
        "--reviewer-identity": reviewer,
        "--blast-class": blast_class,
        "--forge": "gitlab",
        "--executing-loop-identity": "merge-loop",
    }
    try:
        issued = call_command(
            "ticket",
            "clear",
            str(pr.number),
            pr.slug,
            *(part for pair in clear_options.items() for part in pair),
            stdout=output,
            stderr=errors,
        )
    except (CommandError, SystemExit) as refused:
        written = [line.strip() for line in (output.getvalue() + errors.getvalue()).splitlines() if line.strip()]
        return followup_signal("clear_refused", url, written[-1] if written else str(refused))
    clear_id = int(issued.get("clear_id") or 0) if isinstance(issued, dict) else 0
    return clear_id or followup_signal("clear_refused", url, "ticket clear issued no CLEAR")


def merge_clear(
    pr: PrSummary,
    clear_id: int,
    reviewer: str,
    blast_class: str,
    merging: AbstractContextManager[None] | None = None,
) -> ScanSignal:
    url, slug = pr.url, pr.slug
    with merging or nullcontext():
        merged, merged_sha, error, escalation, standing_delegation_by = CallCommandMergeKeystone().merge_clear(
            clear_id=clear_id, human_authorized=standing_substrate_authorizer(slug, blast_class)
        )
    if escalation == MergeTrainJoinedError.escalation_kind:
        return followup_signal("train_joined", url, error)
    if not merged:
        return followup_signal("merge_refused", url, error or escalation or "the keystone did not merge")
    if standing_delegation_by:
        ping_substrate_auto_merged(
            NotifyWithFallbackSubstratePinger(),
            pr=pr,
            clear=MergeClear.objects.get(pk=clear_id),
            authorizer=standing_delegation_by,
            merged_sha=merged_sha,
        )
    return followup_signal("merged", url, f"merged at {merged_sha[:8]} (CLEAR {clear_id}, reviewer {reviewer})")


def standing_substrate_authorizer(slug: str, blast_class: str) -> str:
    # As core's pr_sweep: substrate only, read off the overlay the keystone attributes the repo to.
    if blast_class != MergeClear.BlastClass.SUBSTRATE:
        return ""
    return configured_substrate_grant(overlay_name=resolve_overlay_by_repo_identity(slug)).delegated_by
