"""``render_phase`` — finalize one tick into the statusline + sidecars.

The closing stage of a tick: project the dispatched actions into the
statusline zones, refresh the ``tick-meta.json`` freshness header and the
``open-prs.json`` cache, fold in the live-loop / open-PR / t3-master
anchors, and write the rendered statusline. The idle (no-jobs) tick takes
the same closing stage with an empty zone set so even a quiet tick keeps
the running-loops and open-PR anchors live.

Splitting this out of ``run_tick`` leaves the loop's per-tick entry point a thin
pipeline of named phases — ``sweep`` then ``scan`` then ``act`` then ``render`` — with
no inline body.
"""

import datetime as dt
import logging
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.loop.job_identity import _ScannerJob
from teatree.loop.phases.orchestrate import orchestrate_phase
from teatree.loop.rendering import _populate_dashboard_head, zones_for
from teatree.loop.scanners.board_reconcile import reconcile_board
from teatree.loop.statusline import StatuslineZones, render
from teatree.loop.tick_freshness import _write_tick_meta
from teatree.loop.tick_resolvers import _identity_alias_groups_for_overlay

if TYPE_CHECKING:
    from teatree.loop.scanners.base import ScanSignal
    from teatree.loop.tick import TickReport, TickRequest

logger = logging.getLogger(__name__)
_SELF_IMPROVE_WIDTH = 200


def render_phase(
    report: "TickReport",
    request: "TickRequest",
    *,
    jobs: list[_ScannerJob],
    statusline_path: Path | None = None,
    colorize: bool | None = None,
) -> None:
    """Render the tick's statusline + sidecars onto ``report.statusline_path``.

    An active tick (``jobs`` non-empty) projects the dispatched actions into
    statusline zones, plans the admit budget,
    and surfaces any scanner errors. An idle tick (empty ``jobs``) renders an
    empty zone set carrying only the live-loop / open-PR / t3-master anchors
    so a quiet tick still keeps the dashboard live. Both paths write the
    open-PR cache, fold in the open-PR + t3-master anchors and refresh the
    tick timestamp once the rendered content is available.
    """
    _reconcile_health()
    if jobs:
        zones = zones_for(report.actions, colorize=colorize, identity_aliases=_identity_aliases_for_request(request))
        _orchestrate(statusline_path=statusline_path)
    else:
        zones = StatuslineZones()
        _populate_dashboard_head(zones, colorize=colorize)
    _append_self_improve_firings(zones)
    _write_open_prs_cache(report.signals, target=statusline_path)
    _reconcile_merged_tickets()
    _populate_open_prs_in_anchors(zones, target=statusline_path, colorize=colorize)
    if jobs and report.errors:
        zones.action_needed.append(f"scanner errors: {', '.join(report.errors)}")
    _populate_loop_owner_anchor(zones)
    report.statusline_path = render(zones, target=statusline_path, colorize=colorize)
    _write_tick_meta(report.started_at, target=statusline_path)


def _append_self_improve_firings(zones: StatuslineZones) -> None:
    """Show one counted line for active statusline-rung incidents."""
    try:
        from teatree.core.models.self_improve_firing import SelfImproveFiring

        active = SelfImproveFiring.objects.filter(
            resolved_at__isnull=True,
            last_action=SelfImproveFiring.Action.STATUSLINE,
        ).values_list("detector", "payload", "first_fired_at")
        by_kind: dict[str, Counter[str]] = defaultdict(Counter)
        now = dt.datetime.now(tz=dt.UTC)
        age_days = 0
        for detector, raw_payload, first_fired_at in active:
            payload = raw_payload if isinstance(raw_payload, dict) else {}
            kind = payload.get("kind")
            cause = payload.get("cause", "cause unreported")
            count = payload.get("count", 1)
            if not isinstance(kind, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", kind) or kind == "unknown":
                kind = detector if re.fullmatch(r"[a-z0-9_]{1,128}", detector) else "detector_unreported"
            cause = (
                cause
                if isinstance(cause, str) and cause != "unknown" and re.fullmatch(r"[a-z0-9_\-]{1,64}", cause)
                else "cause unreported"
            )
            count = count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 1
            by_kind[kind][cause] += count
            age_days = max(age_days, (now - first_fired_at).days)
        if not by_kind:
            return
        zones.action_needed.append(_SelfImproveSummary(by_kind, age_days).render())
    except Exception:  # statusline must still render if the ledger is unavailable
        logger.debug("self-improve statusline ledger unavailable", exc_info=True)


class _SelfImproveSummary:
    def __init__(self, by_kind: dict[str, Counter[str]], age_days: int) -> None:
        self.kinds = [
            (kind, sorted(causes.items(), key=lambda item: (-item[1], item[0])))
            for kind, causes in sorted(by_kind.items(), key=lambda item: (-sum(item[1].values()), item[0]))
        ]
        self.age_days = age_days
        self.visible_kinds = len(self.kinds)
        self.visible_causes = [len(causes) for _, causes in self.kinds]

    def render(self) -> str:
        line = self._line()
        while len(line) > _SELF_IMPROVE_WIDTH:
            if self.visible_causes[self.visible_kinds - 1] > 1:
                self.visible_causes[self.visible_kinds - 1] -= 1
            elif self.visible_kinds > 1:
                self.visible_kinds -= 1
            else:
                break
            line = self._line()
        if len(line) <= _SELF_IMPROVE_WIDTH:
            return line
        tail = []
        omitted_kinds = len(self.kinds) - self.visible_kinds
        if omitted_kinds:
            tail.append(f"+{omitted_kinds} more {'kind' if omitted_kinds == 1 else 'kinds'}")
        if self.age_days >= 1:
            tail.append(f"oldest {self.age_days}d")
        suffix = f" | {' | '.join(tail)}" if tail else ""
        return f"{line.split(' | ', maxsplit=1)[0][: _SELF_IMPROVE_WIDTH - len(suffix) - 1]}…{suffix}"

    def _line(self) -> str:
        parts = []
        for index, (kind, causes) in enumerate(self.kinds[: self.visible_kinds]):
            total = sum(count for _, count in causes)
            if kind == "detector_unreported" and causes == [("cause unreported", total)]:
                parts.append(f"unknown {total}")
                continue
            cause_parts = [f"{cause} {count}" for cause, count in causes[: self.visible_causes[index]]]
            omitted = len(causes) - self.visible_causes[index]
            if omitted:
                cause_parts.append(f"+{omitted} more {'cause' if omitted == 1 else 'causes'}")
            parts.append(f"{kind} {total} ({', '.join(cause_parts)})")
        omitted_kinds = len(self.kinds) - self.visible_kinds
        if omitted_kinds:
            parts.append(f"+{omitted_kinds} more {'kind' if omitted_kinds == 1 else 'kinds'}")
        if self.age_days >= 1:
            parts.append(f"oldest {self.age_days}d")
        return f"self-improve: {' | '.join(parts)}"


def _reconcile_health() -> None:
    """Refresh the operational-health registry once per tick, fail-open.

    The reconcile derives the ``KnownIssue`` rows the read-only statusline chip
    reads back this same render, so the chip is current. Any error degrades to a
    no-op — a broken health read never blocks the tick's render.
    """
    try:
        from teatree.core.factory.operational_health import reconcile_health

        reconcile_health()
    except Exception:  # noqa: BLE001 — fail-open: a broken health reconcile must never block the tick's render
        logger.debug("operational-health reconcile skipped — tick render continues")


def _orchestrate(*, statusline_path: Path | None) -> None:
    """Plan the admit BUDGET — the read-only fan-out ceiling.

    The reconciled fan-out keeps exactly ONE claim point: the live
    ``claim_next`` CAS. ``orchestrate_phase`` is a read-only PLANNER here — it
    never claims in the tick. Instead it computes the clamped fan-out cap and
    persists it as a BUDGET ceiling to the tick-meta sidecar for the live
    claimer to read.

    The target is persisted as a budget. The phase never claims work.

    Fully fail-open — any planner or sidecar error degrades to a
    no-op, like every
    other tick phase. A failed budget write leaves the sidecar without the key,
    which the reader treats as unclamped: fail-safe by construction.
    """
    try:
        from teatree.loop.admit_budget import write_admit_budget
        from teatree.loop.statusline import default_path

        target = statusline_path or default_path()
        manifest = orchestrate_phase(claim=False)
        # The TARGET, not the marginal ``cap``: the claimer's gate is
        # ``in_flight >= budget``, so the ceiling must be the pool-refill target
        # for a below-target exit to re-admit next tick.
        write_admit_budget(manifest.target, statusline_path=target)
    except Exception:
        logger.exception("orchestrate_phase budget planning failed — tick continues")


def _identity_aliases_for_request(request: "TickRequest") -> tuple[tuple[str, ...], ...]:
    """Union the identity-alias groups across every overlay in *request*.

    The renderer suppresses a reassignment between two handles of the same
    human and collapses each handle to its group's canonical name. Fails
    open: any config-read error degrades to no suppression.

    Reads the same explicit groups as the disposition scanner.
    """
    groups: list[tuple[str, ...]] = []
    try:
        for backend in request.backends or []:
            groups.extend(_identity_alias_groups_for_overlay(backend.name, backend))
    except Exception:  # noqa: BLE001 — rendering is best-effort; a failure degrades to no groups
        return ()
    return tuple(groups)


def _write_open_prs_cache(signals: "list[ScanSignal]", *, target: Path | None) -> None:
    """Snapshot the tick's open PRs to the ``open-prs.json`` sidecar.

    Projects the ``my_pr.*`` signals the scanners already produced — no extra
    code-host call — so the statusline's open-PR anchor reads a fresh cache
    without ever hitting the API itself. Writing on every tick (even with an
    empty signal list) keeps the cache from going stale when the last PR is
    merged. Fails open: any import/write error degrades to a no-op so a broken
    snapshot can never abort the tick.
    """
    try:
        from teatree.loop.open_prs import open_prs_from_signals, write_open_prs_cache
        from teatree.loop.statusline import default_path

        write_open_prs_cache(open_prs_from_signals(signals), statusline_path=target or default_path())
    except Exception:  # noqa: BLE001 — the open-PRs cache write is best-effort; a failure degrades to no-op
        return


def _reconcile_merged_tickets() -> None:
    """Advance any ticket stranded in a pre-merged state whose PR already merged.

    Runs after the act phase's :func:`~teatree.loop.phases.act.reconcile_scanned_prs`, so a row flipped to
    MERGED this same tick reconciles its ticket immediately. Closes the out-of-keystone-merge wedge
    where an author ticket entered via a non-ladder phase (``debugging``) has no
    automatic exit from ``NOT_STARTED``. Only the no-network rule runs here — the
    live forge probes are the cadenced ``board_reconcile`` scanner's job, so the
    per-tick render never issues an API call. Fails open: any error degrades to a
    no-op so a bad row can never abort the tick.
    """
    try:
        reconcile_board(probe_forge=False)
    except Exception:  # noqa: BLE001 — the merged-ticket reconcile is best-effort; a failure degrades to no-op
        return


def _populate_open_prs_in_anchors(zones: StatuslineZones, *, target: Path | None, colorize: bool | None = None) -> None:
    """Append the open-PR summary anchor.

    Reads the snapshot :func:`_write_open_prs_cache` just wrote and folds the
    count/list rows into the anchor zone. Must run AFTER the cache write so
    it reflects this tick, not the previous one. Fails open: any import/read
    error degrades to a no-op so a broken cache can never blank the statusline.
    """
    try:
        from teatree.loop.open_prs import open_prs_anchor
        from teatree.loop.statusline import colorize_enabled, default_path

        zones.anchors.extend(
            open_prs_anchor(target=target or default_path(), colorize=colorize_enabled(colorize=colorize))
        )
    except Exception:  # noqa: BLE001 — rendering is best-effort; a failure degrades to no anchor
        return


def _populate_loop_owner_anchor(zones: StatuslineZones) -> None:
    """Append the foreign-hijack t3-master RED line.

    The dashboard head line (the single dedicated line folding the live loops,
    overlays, and health) is populated separately by
    :func:`teatree.loop.rendering._populate_dashboard_head`. This function is
    responsible only for the foreign-hijack RED line surfaced when a different
    live session holds ``t3-master``.

    Fails open: any import/query error degrades to a no-op so a broken
    t3-master read can never blank the statusline.
    """
    try:
        from teatree.core.loop_lease_manager import T3_MASTER_SLOT
        from teatree.core.models import LoopLease
        from teatree.loop.session_identity import current_session_id
        from teatree.loop.statusline import loop_owner_anchor

        status = LoopLease.objects.ownership_status(T3_MASTER_SLOT)
        zone, line = loop_owner_anchor(status, current_session_id())
    except Exception:  # noqa: BLE001 — rendering is best-effort; a failure degrades to no anchor
        return
    if line:
        getattr(zones, zone).append(line)


def rerender_statusline(target: Path | None = None, *, colorize: bool | None = None) -> Path:
    """Re-render the statusline from current state without a full tick.

    Runs the idle (no-jobs) render path — the live-loop, open-PR, and t3-master
    anchors over an empty zone set — so a stale merged-PR / terminal-ticket URL
    drops out of the rendered file. This is the idempotent self-heal seam the
    domain-layer ``StaleStatuslineEntryDetector`` cannot reach itself (it would
    invert the tach-enforced dependency DAG); the orchestration layer injects it
    as the action-ladder ``auto_fix_callable``, retiring the prior
    ``_default_rerender`` no-op.

    A re-render runs NO scan, so it has no fresh ``my_pr.*`` signals — it must
    leave the ``open-prs.json`` snapshot intact (the full-tick scan path owns
    that cache). The open-PR anchor reads the existing snapshot via
    :func:`_populate_open_prs_in_anchors`, so the genuinely-open PRs survive the
    refresh. Writing an empty cache here (the prior behaviour) wiped every open
    PR a real scan had recorded, blanking the anchor until the next full tick.
    """
    zones = StatuslineZones()
    _populate_dashboard_head(zones, colorize=colorize)
    _append_self_improve_firings(zones)
    _populate_open_prs_in_anchors(zones, target=target, colorize=colorize)
    _populate_loop_owner_anchor(zones)
    return render(zones, target=target, colorize=colorize)


def self_improve_rerender(_report: object) -> None:
    """Action-ladder ``auto_fix_callable`` adapter for the statusline self-heal.

    Bridges the ladder's ``Callable[[DetectorReport], None]`` signature to the
    parameterless idle re-render. The orchestration entry point that drives the
    cheap self-improve tier injects this as the ladder's ``auto_fix_callable`` — the
    dedicated ``loop_self_improve`` slot — so the
    domain-layer ``StaleStatuslineEntryDetector`` never reaches up into this
    orchestration render seam itself (which would invert the tach-enforced DAG).
    The ladder only invokes it once a whitelisted ``auto_fix`` report reaches the
    ``auto_fix`` rung; the report is unused here (the heal reads current state).
    """
    rerender_statusline()
