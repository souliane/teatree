"""Recorded live PR facts within the board reconciliation pass's shared read budget."""

from collections.abc import Callable

from teatree.core.forge_read import is_definite
from teatree.core.models import PullRequest, ScanCursor
from teatree.loop.scanners.board_reconcile_reads import read_with_attempts

_MAX_PROBES = 32


def reconcile_pr_facts(
    *, overlay: str, dry_run: bool, probe_budget: int, read_state: Callable[[str], str]
) -> tuple[dict[str, int], dict[str, str]]:
    candidates = PullRequest.objects.live().order_by("pk")
    if overlay:
        candidates = candidates.filter(overlay=overlay)
    total = candidates.count()
    scope = f"board_reconcile:pr_facts:{overlay}"
    after = ScanCursor.objects.last_read(scope)
    position = int(after) if after is not None and after.isdecimal() else 0
    limit = min(_MAX_PROBES, max(0, probe_budget))
    rows = list(candidates.filter(pk__gt=position)[:limit])
    if len(rows) < limit and position:
        rows.extend(candidates.filter(pk__lte=position)[: limit - len(rows)])
    outcomes, attempts = read_with_attempts(rows, lambda row: read_state(row.url))
    if attempts and not dry_run:
        ScanCursor.objects.read(scope, str(attempts[-1].pk))
    settled = sum(PullRequest.objects.settle_forge_state(row, state, dry_run=dry_run) for row, state in outcomes)
    facts = {
        "selected": len(rows),
        "attempted": len(attempts),
        "completed": len(outcomes),
        "settled": settled,
        "unknown": len(attempts) - sum(is_definite(state) for _row, state in outcomes),
        "not_started": len(rows) - len(attempts),
        "remaining": max(0, total - len(rows)),
    }
    return facts, {row.url: state for row, state in outcomes}
