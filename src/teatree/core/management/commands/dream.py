"""``manage.py dream`` — drive the idle-time memory-consolidation cron.

The command owns the cron mechanics around the distillation engine
(:func:`teatree.loops.dream.engine.run_consolidation`, phases 1-3) and drives the
file-side phases 4-6 (cross-link / re-index / decay) after it:

``run`` is the manual escape hatch: it runs a pass NOW regardless of cadence,
with an optional ``--since`` window bound and a ``--dry-run`` no-write mode.
``tick`` is the off-live-tick entry the worker's ``drive_off_live_tick_loops`` chain
fires: it runs a pass only when the ``dream`` Loop
row is due (``Loop.is_due`` / ``last_run_at`` — the ONE cadence ledger) and the
single enable verdict (``Loop.enabled`` + ``LoopState``) admits it, bumping
``last_run_at`` on a successful fire.

Both acquire the in-flight ``LoopLease`` (``dream-tick``) first so two passes
never overlap — the loser SKIPs (the CAS), unless the holder's pid is
PROVABLY dead, in which case
:mod:`teatree.loops.dream.lease` reclaims it. On a successful pass the
``DreamRunMarker`` is stamped succeeded (clearing the staleness alarm); a failed pass
bumps only the attempt timestamp, so staleness keeps firing until a clean run lands.

The process EXIT CODE mirrors that marker (:class:`PassOutcome`): a pass that
ran and did not stamp success exits non-zero, so a caller can tell a blocked pass from
a healthy one without reading a worker log.

Anything touching the ORM is a management command (docs/blueprint/agent-guide-data.md § "Deciding Where
a New Command Lives"); ``t3 dream`` is the thin Typer wrapper that delegates
here via ``call_command``.
"""

import datetime as dt
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlparse

import typer
from django_typer.management import TyperCommand, command

from teatree.core.management.commands._dream_gap_commands import DreamGapCommands
from teatree.core.management.commands._dream_report import TailTimings, _ResultFragments
from teatree.core.modelkit.loop_runs import loop_run_scope
from teatree.core.models.dream_gap_ledger import dream_umbrella_url
from teatree.core.runtime_host import require_kubernetes
from teatree.loops.dream.funnel import record_funnel
from teatree.loops.dream.loop import DREAM_LOOP_NAME
from teatree.loops.dream.pass_config import PassBudget
from teatree.loops.dream.stranded_hosts import release_stranded_hosts
from teatree.loops.tick_cost import record_tick_cost
from teatree.token_report import local_eval_reserve_decision
from teatree.utils.url_slug import slug_from_issue_or_pr_url

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.loops.dream.batch_promote import PromotionBatch
    from teatree.loops.dream.engine import DreamRunResult
    from teatree.loops.dream.gap_phases import GapPromotionPhases
    from teatree.loops.dream.phase_runner import MemoryPhaseRunner


class PassOutcome(StrEnum):
    """What one invocation did — the sole input to the process exit code.

    The exit code MIRRORS the marker: a pass that ran and did not stamp
    ``last_succeeded_at`` is ``FAILED`` and exits non-zero, so a blocked pass never
    looks like a healthy one to its caller. ``SKIPPED`` (disabled, not due, lease held)
    never ran a pass, and ``DRY_RUN`` never writes a marker by design — neither is a
    failure, so both exit 0.
    """

    STAMPED = "stamped"
    SKIPPED = "skipped"
    DRY_RUN = "dry_run"
    FAILED = "failed"


class Command(DreamGapCommands, TyperCommand):
    help = "Drive the idle-time memory-consolidation (dreaming) cron."

    @command(name="run")
    def run(
        self,
        *,
        since: Annotated[
            str,
            typer.Option(
                "--since", help="ISO-8601 bound: replay whole transcripts written since then (default: unread parts)."
            ),
        ] = "",
        dry_run: Annotated[
            bool,
            typer.Option("--dry-run", help="Do everything except writing ConsolidatedMemory rows / the marker."),
        ] = False,
    ) -> None:
        """Run one consolidation pass NOW (manual escape hatch; ignores cadence)."""
        require_kubernetes()
        _surface_exit_code(
            self._run_pass(
                since=_parse_since(since),
                dry_run=dry_run,
                enforce_cadence=False,
            )
        )

    @command(name="tick")
    def tick(self) -> None:
        """Run one consolidation pass IF the dream cadence has elapsed (cron entry).

        The eval-derivation seam is always live.
        """
        require_kubernetes()
        found_work = False
        try:
            outcome = self._run_pass(
                since=None,
                dry_run=False,
                enforce_cadence=True,
            )
            found_work = outcome is not PassOutcome.SKIPPED
        finally:
            record_tick_cost(DREAM_LOOP_NAME, found_work=found_work)
        _surface_exit_code(outcome)

    @command(name="compliance")
    def compliance(self) -> None:
        """Print the latest instruction-compliance snapshot — read-only."""
        from teatree.loops.dream.compliance import render_compliance_show

        for line in render_compliance_show():
            self.stdout.write(line)

    def _run_pass(
        self,
        *,
        since: dt.datetime | None,
        dry_run: bool,
        enforce_cadence: bool,
    ) -> PassOutcome:
        import os

        from django.utils import timezone

        from teatree.core.models import DreamRunMarker, Loop, LoopLease
        from teatree.loops.dream import lease
        from teatree.loops.dream.loop import (
            DREAM_LEASE_NAME,
            DREAM_LEASE_SECONDS,
            DREAM_PASS_BUDGET_SECONDS,
            DREAM_RETRY_BACKOFF_SECONDS,
            DREAM_TAIL_RESERVE_SECONDS,
            MINI_LOOP,
        )
        from teatree.loops.enable_verdict import loop_admits

        now = timezone.now()
        if enforce_cadence:
            # The ONE cadence ledger: the dream Loop row's is_due / last_run_at, gated
            # by the single enable verdict (Loop.enabled + LoopState) — never a second
            # cadence ledger. dream is off_live_tick, so the live tick never bumps
            # this row; t3 dream tick owns its last_run_at alone.
            row = Loop.objects.filter(name=MINI_LOOP.name).first()
            if row is None or not loop_admits(MINI_LOOP.name):
                self.stdout.write("SKIP  dream loop disabled (no enabled Loop row / LoopState hold).")
                return PassOutcome.SKIPPED
            if not row.is_due(now):
                self.stdout.write("SKIP  dream cadence not elapsed.")
                return PassOutcome.SKIPPED
            # Cadence alone cannot bound the RETRY rate. `is_due` reads `last_run_at`,
            # which only a STAMPED pass bumps (a failed pass keeps retrying rather
            # than waiting out the full day) — so a pass that ends without stamping
            # leaves the loop due and the 600s driver chain relaunches it on its very
            # next fire, forever. `last_attempt_at` is the anchor no pass may withhold:
            # it is stamped below BEFORE the pass, so a SIGKILLed pass still moves it.
            backoff_left = _retry_backoff_remaining(row.last_attempt_at, now, DREAM_RETRY_BACKOFF_SECONDS)
            if backoff_left > 0:
                self.stdout.write(
                    f"SKIP  dream retry backoff — {backoff_left / 60:.0f} min left of the "
                    f"{DREAM_RETRY_BACKOFF_SECONDS / 3600:.0f}h floor since the last attempt.",
                )
                return PassOutcome.SKIPPED

        owner = lease.lease_owner(os.getpid())
        verdict = lease.acquire(owner=owner, lease_seconds=DREAM_LEASE_SECONDS)
        if verdict.message:
            self.stdout.write(verdict.message)
        if not verdict.acquired:
            return PassOutcome.SKIPPED

        # BEFORE the pass, not after: a pass killed at its deadline never reaches a line
        # below this one, and the liveness anchor has to survive that.
        if enforce_cadence:
            Loop.objects.mark_attempted(MINI_LOOP.name, now)

        # The pass's wall clock opens AFTER the lease is won, because a pass that
        # SKIPped never spent any of it. Everything metered inside the pass is measured
        # against this, and `tail_reserve` is what it may not spend.
        budget = PassBudget.start(total=DREAM_PASS_BUDGET_SECONDS, tail_reserve=DREAM_TAIL_RESERVE_SECONDS)
        try:
            with loop_run_scope(MINI_LOOP.name):
                outcome = self._consolidate_and_mark(since=since, dry_run=dry_run, now=now, budget=budget)
        finally:
            LoopLease.objects.release(DREAM_LEASE_NAME, owner=owner)

        # The cadence anchor stays gated on success — a pass that stamped nothing is retried
        # on the next driver fire rather than waiting out the full day.
        if enforce_cadence and outcome is PassOutcome.STAMPED:
            Loop.objects.mark_run(MINI_LOOP.name, now)

        # Re-read confirmation so a stamped success can be cited (resilience #7).
        if not dry_run:
            marker = DreamRunMarker.objects.filter(name=DreamRunMarker.NAME).first()
            stamped = marker.last_succeeded_at.isoformat() if marker and marker.last_succeeded_at else "none"
            self.stdout.write(f"      dream marker last_succeeded_at={stamped}")

        return outcome

    def _consolidate_and_mark(
        self,
        *,
        since: dt.datetime | None,
        dry_run: bool,
        now: dt.datetime,
        budget: PassBudget | None = None,
    ) -> PassOutcome:
        from teatree.core.models.dream_run_marker import OUTCOME_FAILED, OUTCOME_GATES_FAILED, DreamRunMarker
        from teatree.loops.dream import engine
        from teatree.loops.dream.eval_proposer import EvalProposalRequest

        request = EvalProposalRequest()
        # Clear the previous pass's terminal outcome BEFORE this one runs: a pass
        # SIGKILLed mid-flight then leaves it blank, which is what lets the doctor tell
        # "killed before reaching a verdict" from "the gates refused it".
        if not dry_run:
            DreamRunMarker.objects.mark_attempted(now)
        try:
            result = engine.run_consolidation(
                overlay="",
                since=since,
                dry_run=dry_run,
                eval_proposals=request,
                distill=engine.DistillPolicy(budget=budget),
            )
        except Exception as exc:  # noqa: BLE001 — a dream pass failure is marked attempted + reported, never crashes the command
            if not dry_run:
                DreamRunMarker.objects.mark_attempted(
                    now, outcome=OUTCOME_FAILED, failure_detail=f"{type(exc).__name__}: {exc}"
                )
            self.stdout.write(f"FAIL  dream pass raised: {type(exc).__name__}: {exc}")
            return PassOutcome.FAILED

        clauses = _ResultFragments.of(result)

        # A broken/raised batch means PART of the corpus was not folded in, so the pass
        # may never stamp success — but it must not short-circuit the rest of the pass
        # either. `write_clusters` has ALREADY persisted the rows the HEALTHY batches
        # produced by the time this is known, so returning here left those rows behind and
        # skipped the very phases that reconcile them: cross-link, re-index, decay, and the
        # §4 acceptance gates. Report it loudly and carry on; the marker is withheld at the
        # bottom, where every other "do not stamp" verdict is already decided.
        if result.distillation_broken:
            self._report_broken_distillation(result)

        if dry_run:
            self.stdout.write(
                f"DRY   dream pass — {result.clusters_recorded} cluster(s) would be recorded "
                f"from {result.members_replayed} member(s){clauses.distilled}{clauses.evals}"
                f"{clauses.empty}{clauses.rejected}{clauses.deferred}{clauses.budget_stopped}{clauses.broken}; "
                "no rows or marker written.",
            )
            # A preview wrote nothing, so there are no rows to reconcile — the carry-on
            # above buys nothing here, and the outcome stays what it has always been.
            return PassOutcome.FAILED if result.distillation_broken else PassOutcome.DRY_RUN

        if result.members_replayed == 0:
            # No transcript was replayed, so nothing was distilled — the
            # consolidation pass stays attempted-not-succeeded (staleness keeps
            # firing). But the file-side phases 4-6 operate on the on-disk memory
            # set (discover_memory_dirs), independent of the transcript extract,
            # so a 0-member pass must still run them — otherwise decay can never
            # archive stale memories and the index is never re-derived on a quiet
            # night.
            memory_phases = self._run_memory_phases(dry_run=dry_run)
            DreamRunMarker.objects.mark_attempted(
                now, outcome=OUTCOME_FAILED, failure_detail="0 transcript members replayed"
            )
            self.stdout.write(
                f"WARN  dream pass found 0 transcript members — marker NOT stamped succeeded{memory_phases}.",
            )
            return PassOutcome.FAILED

        # ONE batch for the whole pass, shared by every promoting phase: each
        # phase COLLECTS its gaps into it and the batch is queued for the backlog sweep
        # after every phase has run — see ``_promote_batch`` below.
        from teatree.loops.dream.batch_promote import PromotionBatch

        promotion = PromotionBatch()
        phases = self._gap_phases()
        # The phases after the consolidation call are timed, so the log says WHICH one
        # consumes the tail. The clause rides the terminal pass line, green or not; a
        # killed pass has none.
        timings = TailTimings()
        with timings.phase("eval-promote"):
            promoted = self._promote_candidates(dry_run=dry_run)
        # Phase 3c runs BEFORE the gates so gate (g) reads the just-persisted
        # compliance records (a recurrence remediated with a memory FAILS the pass).
        # Measurement is the root KPI — it runs on every pass and reuses the
        # extract the engine already built.
        with timings.phase("compliance"):
            compliance = phases.run_compliance(extract=result.extract, dry_run=dry_run, batch=promotion)
        with timings.phase("automation-asks"):
            automation_asks = phases.run_automation_asks(extract=result.extract, dry_run=dry_run, batch=promotion)
        with timings.phase("memory-phases+gates"):
            memory_phases, gates_passed, gates_summary = self._run_memory_phases_and_gates(
                clusters_recorded=result.clusters_recorded, dry_run=dry_run
            )
        with timings.phase("memory-promote"):
            memory_promote = phases.run_memory_promotion(dry_run=dry_run, batch=promotion)
        # Every promoting phase above has now COLLECTED its gaps — queue them for the
        # backlog sweep and reconcile whichever hosts merged.
        with timings.phase("promotion-batch"):
            deferred = self._promote_batch(batch=promotion, dry_run=dry_run) + timings.summary

        # The §4 acceptance gates make the pass anti-vacuous: a lossy / delete-only
        # / no-op consolidation FAILS a gate, and a failing gate must NOT stamp
        # success — staleness keeps firing until a faithful pass lands. A
        # broken/raised distiller batch joins them here rather than short-circuiting
        # above, so the maintenance phases still run over the rows that WERE written
        # while the marker is still withheld.
        if not gates_passed or result.distillation_broken:
            reason = "acceptance gate(s) FAILED" if not gates_passed else "the distiller FAILED on some batch(es)"
            DreamRunMarker.objects.mark_attempted(
                now,
                outcome=OUTCOME_GATES_FAILED if not gates_passed else OUTCOME_FAILED,
                failure_detail=gates_summary.strip("; ") if not gates_passed else reason,
            )
            self.stdout.write(
                f"WARN  dream pass — {result.clusters_recorded} cluster(s) recorded "
                f"from {result.members_replayed} member(s){clauses.distilled}{clauses.evals}"
                f"{clauses.empty}{clauses.rejected}"
                f"{promoted}{compliance}{automation_asks}"
                f"{memory_phases}{memory_promote}{deferred}{gates_summary}{clauses.deferred}"
                f"{clauses.budget_stopped}{clauses.broken}; "
                f"{reason} — marker NOT stamped succeeded.",
            )
            return PassOutcome.FAILED

        DreamRunMarker.objects.mark_succeeded(now)
        self.stdout.write(
            f"OK    dream pass — {result.clusters_recorded} cluster(s) recorded "
            f"from {result.members_replayed} member(s){clauses.distilled}{clauses.evals}"
            f"{clauses.empty}{clauses.rejected}"
            f"{promoted}{compliance}{automation_asks}"
            f"{memory_phases}{memory_promote}{deferred}{gates_summary}{clauses.deferred}{clauses.budget_stopped}.",
        )
        return PassOutcome.STAMPED

    def _report_broken_distillation(self, result: "DreamRunResult") -> None:
        """Print WHY the distiller produced nothing, quoting the reply it could not parse.

        The reply is the actionable part: ``Not logged in · Please run /login`` names an
        auth gap the operator fixes in one step, where a bare ``unparsable`` reads like
        a model formatting slip.

        Says "on N batch(es)", not "NO consolidation happened": the failure is per-batch,
        the healthy batches' clusters are already in the ledger, and the pass carries on
        through the maintenance phases that reconcile them. The marker is still withheld.
        """
        self.stdout.write(
            f"FAIL  dream distiller could not do its job on "
            f"{result.broken_batches} broken + {result.failed_batches} raised batch(es) "
            f"over {result.snippets_distilled} snippet(s); those batches were NOT consolidated, "
            "the distill cursor is HELD so they are re-reached next pass, and the marker is "
            "NOT stamped succeeded.",
        )
        for line in result.distill_diagnostics:
            self.stdout.write(f"      {line}")

    def _promote_candidates(self, *, dry_run: bool) -> str:
        """Queue validated scenarios on the dream ticket for a coding PR (never raises).

        Each candidate clears the NON-BYPASSABLE anti-vacuity guard
        (:func:`teatree.loops.dream.promote.guard_can_fail`) AND a live-model pass@k
        before its full scenario and fixtures are put on the umbrella ticket. A
        promotion failure is reported in the summary line, never crashing the pass.
        """
        try:
            from teatree.loops.dream import promote
            from teatree.loops.dream.eval_proposer import _default_proposals_path

            reserve = local_eval_reserve_decision()
            if not reserve.met:
                return f"; eval promotion parked: {reserve.reason}{self._derive_evals(dry_run=dry_run)}"
            validator = promote.build_live_validator()
            outcomes = promote.promote_proposals_file(
                _default_proposals_path(), dry_run=dry_run, live_gate=promote.LiveGate(validator=validator)
            )
        except Exception as exc:  # noqa: BLE001 — an eval-promotion failure degrades to a WARN clause
            return f"; WARN eval promotion raised: {type(exc).__name__}: {exc}"
        promoted = sum(1 for o in outcomes if o.promoted)
        withheld = len(outcomes) - promoted
        derived = self._derive_evals(dry_run=dry_run)
        if not outcomes:
            return derived
        return f"; queued {promoted} eval scenario(s) for coding, withheld {withheld} candidate(s){derived}"

    def _derive_evals(self, *, dry_run: bool) -> str:
        """Stage LLM-derived full scenarios from the candidate queue; never raises.

        Each candidate is synthesized into a full ``under_load`` scenario, teeth-checked,
        and STAGED for a human/maker to ratify via a PR — never auto-committed to the
        live suite. A failure is reported in the summary line, never crashing the pass.
        """
        try:
            from teatree.loops.dream import llm_eval_proposer
            from teatree.loops.dream.eval_proposer import _default_proposals_path

            outcomes = llm_eval_proposer.stage_proposals_file(_default_proposals_path(), dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 — an eval-derivation failure degrades to a WARN clause
            return f"; WARN eval derivation raised: {type(exc).__name__}: {exc}"
        if not outcomes:
            return ""
        staged = sum(1 for o in outcomes if o.derived)
        return f"; staged {staged} derived eval(s) for review, dropped {len(outcomes) - staged}"

    @staticmethod
    def _teatree_backlog_host() -> "tuple[CodeHostBackend | None, str]":
        """The forge client for the dream umbrella issue, and the repo slug parsed from its URL."""
        from teatree.loops.dream.umbrella_ledger import code_host_for

        umbrella = dream_umbrella_url()
        return code_host_for(umbrella), slug_from_issue_or_pr_url(urlparse(umbrella).path)

    def _promote_batch(self, *, batch: "PromotionBatch", dry_run: bool) -> str:
        """Queue the pass's collected gaps for the backlog sweep, then reconcile delivered batch gaps.

        Runs unconditionally after every promoting phase has collected its gaps into
        *batch*. A queued gap nudges the backlog sweep rather than waiting for its daily
        fire. A failure degrades to a WARN clause, never crashing the pass that already
        stamped its other work.
        """
        from teatree.loops.backlog_sweep.loop import nudge_for_dream_gaps
        from teatree.loops.dream import batch_promote

        try:
            umbrella = dream_umbrella_url()
            outcome = batch_promote.promote_batch(umbrella_url=umbrella, batch=batch, dry_run=dry_run)
            host, _repo = self._teatree_backlog_host()
            reconciled = [] if dry_run or host is None else batch_promote.reconcile_batches(host, umbrella_url=umbrella)
            released = None if dry_run else release_stranded_hosts(umbrella_url=umbrella)
            nudged = (
                bool(outcome.queued or (released is not None and released.returned_gaps)) and nudge_for_dream_gaps()
            )
            if released is not None:
                record_funnel(umbrella_url=umbrella, batch=batch)
        except Exception as exc:  # noqa: BLE001 — a batch-promotion failure degrades to a WARN clause
            return batch.summary + f"; WARN batch promotion raised: {type(exc).__name__}: {exc}"
        summary = batch.summary
        if outcome.queued:
            summary += f"; queued {outcome.gap_count} gap(s) for the backlog sweep" + (
                " (sweep queued)" if nudged else ""
            )
        elif outcome.gap_count and not dry_run:
            summary += f"; WARN {outcome.reason}"
        if reconciled:
            summary += f", reconciled {len(reconciled)} batch ticket(s)"
        if released is not None:
            summary += (
                f"; returned {released.returned_gaps} gap(s) from {released.released_hosts} stranded host(s), "
                f"held {released.held_hosts} host(s)"
            )
            if released.held_reasons:
                summary += ": " + ", ".join(f"{pk} {reason}" for pk, reason in released.held_reasons)
        return summary

    def _gap_phases(self) -> "GapPromotionPhases":
        """The gap-promoting phases (3c/3d/Pass-2), wired to the backlog host resolver."""
        from teatree.loops.dream.gap_phases import GapPromotionPhases

        return GapPromotionPhases(backlog_host_resolver=self._teatree_backlog_host)

    def _phase_runner(self) -> "MemoryPhaseRunner":
        """The composed file-side phase runner, wired to the backlog host resolver."""
        from teatree.loops.dream.phase_runner import MemoryPhaseRunner

        return MemoryPhaseRunner()

    def _run_memory_phases(self, *, dry_run: bool) -> str:
        """Run phases 4-6 over every discovered memory dir (quiet-night path, no gates)."""
        return self._phase_runner().run_memory_phases(dry_run=dry_run)

    def _run_memory_phases_and_gates(self, *, clusters_recorded: int, dry_run: bool) -> "tuple[str, bool, str]":
        """Run phases 4-6 then the §4 acceptance gates, gating success on the gates."""
        return self._phase_runner().run_memory_phases_and_gates(clusters_recorded=clusters_recorded, dry_run=dry_run)


def _retry_backoff_remaining(last_attempt_at: dt.datetime | None, now: dt.datetime, backoff: float) -> float:
    """Seconds still owed to the retry backoff — ``0`` (or less) when a retry may run.

    A loop that has never attempted has nothing to back off from, so it runs.
    """
    if last_attempt_at is None:
        return 0.0
    return backoff - (now - last_attempt_at).total_seconds()


def _surface_exit_code(outcome: PassOutcome) -> None:
    """Turn a pass outcome into the process exit code.

    ``SystemExit``, never ``typer.Exit``: these commands are reached through
    ``call_command``, which swallows ``typer.Exit`` and exits 0 on a real failure
    (docs/blueprint/agent-guide-data.md § "Deciding Where a New Command Lives").
    """
    if outcome is PassOutcome.FAILED:
        raise SystemExit(1)


def _parse_since(raw: str) -> dt.datetime | None:
    """Parse the ``--since`` ISO-8601 string; empty → ``None`` (engine default).

    A naive value (``--since 2026-06-01``) is normalized to the current
    timezone so the ``USE_TZ`` engine never compares naive against aware. A
    malformed value raises ``CommandError`` instead of a raw traceback.
    """
    from django.core.management.base import CommandError
    from django.utils import timezone

    value = raw.strip()
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        msg = f"--since is not a valid ISO-8601 datetime: {value!r}"
        raise CommandError(msg) from exc
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed)
    return parsed
