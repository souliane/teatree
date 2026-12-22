"""``t3 loop`` — loop diagnostics and controls.

The autonomous loops run as durable self-rescheduling loop-timer chains that the
singleton ``t3 worker`` drains in its Kubernetes pod (one ``loop_timer`` chain per enabled
DB ``Loop`` row, each firing ``loops_tick --loop <name>`` on its own cadence —
there is no master tick). The worker also drains the task queue, claiming each
pending task headlessly. This CLI reads and steers that state: ``stop`` explains how to
disable loops; ``list`` / ``status`` read live loop state; and the reactive infra loops
(``self-improve``, ``slack-answer``, ``drain-queue``) each expose a ``status`` subcommand here.

Durability model: the worker owns the per-loop tick cadence, so the DB loops run with
NO Claude Code session open; a preset admitting zero loops stops them entirely — there is
no fallback plane. Ownership is per-loop (the ``loop:<name>`` lease).
"""

import typer

from teatree.cli.lazy_group import LOOP_HELP
from teatree.cli.loop.cadence import register as register_loop_cadence
from teatree.cli.loop.claim_next import claim_next_command
from teatree.cli.loop.directives import directives_app
from teatree.cli.loop.drain_queue import drain_queue_app
from teatree.cli.loop.listing import list_command
from teatree.cli.loop.owner import register as register_loop_owner
from teatree.cli.loop.preset import register as register_loop_preset
from teatree.cli.loop.reclaim_markers import reclaim_markers_command
from teatree.cli.loop.schedule import register as register_loop_schedule
from teatree.cli.loop.slack_answer import slack_answer_app
from teatree.cli.loop.state import register as register_loop_state
from teatree.config import LOOP_CADENCE_SECONDS
from teatree.utils.django_bootstrap import ensure_django

loop_app = typer.Typer(
    name="loop",
    help=LOOP_HELP,
    no_args_is_help=True,
)


@loop_app.command("status")
def status_command() -> None:
    """Show the loop's last-rendered statusline."""
    from teatree.loop.statusline import default_path
    from teatree.loop.statusline_staleness import staleness_banner_for

    target = default_path()
    if not target.is_file():
        typer.echo("No statusline rendered yet — the worker renders it on its first loop tick.")
        raise typer.Exit(code=1)
    # A frozen statusline (dead/stopped loop) is displayed verbatim — prepend a
    # RED staleness banner when the render age crosses the cutoff so the reader
    # is never misled by a confident, hours-old loop line. Fails open to "".
    banner = staleness_banner_for(target, cadence_seconds=LOOP_CADENCE_SECONDS)
    if banner:
        typer.echo(banner)
    typer.echo(target.read_text(encoding="utf-8"))


@loop_app.command("stop")
def stop_command() -> None:
    """Print how to stop the durable, worker-driven loops."""
    typer.echo(
        "To stop the loops, switch to a posture that admits none:\n"
        '    t3 loop preset use off --reason "<why you are stopping>"\n'
        "The worker stays alive with its executors stopped, so the next schedule boundary still "
        "lands; check it with `t3 worker status`. Restart the fleet by picking another preset, or "
        "`t3 loop preset auto` to fall back to the schedule."
    )


# ── self-improve subcommands (BLUEPRINT § 5.7) ───────────────────────

self_improve_app = typer.Typer(
    name="self-improve",
    help=(
        "Self-improving monitor — scheduled smell detection with a tiered "
        "action ladder. The worker runs it on a separate `loop-self-improve` "
        "LoopLease so a long self-improve cycle never blocks a fast per-loop tick "
        "(BLUEPRINT § 5.7)."
    ),
    no_args_is_help=True,
)


@self_improve_app.command("status")
def self_improve_status_command(
    *,
    limit: int = typer.Option(20, "--limit", help="Max firings to show (default 20)."),
) -> None:
    """List the most recent SelfImproveFiring rows."""
    ensure_django()

    from teatree.core.models import SelfImproveFiring

    rows = list(SelfImproveFiring.objects.all()[:limit])
    if not rows:
        typer.echo("No self-improve firings recorded.")
        return
    for row in rows:
        typer.echo(
            f"  [{row.severity}] {row.detector} -> {row.last_action} "
            f"(x{row.action_count}) {row.last_fired_at.isoformat()} :: {row.dedup_key}"
        )


loop_app.add_typer(self_improve_app, name="self-improve")

# The session-scoped t3-master hand-off CLI lives in its own
# module (split by concern; keeps this file under the module-health
# function budget). It registers flat `t3 loop claim/owner/release`.
register_loop_owner(loop_app)

# The reactive Slack-answer subapp is assembled in
# ``teatree.cli.loop.slack_answer`` (imported at module top) so this file stays
# under the module-health public-function cap.
loop_app.add_typer(slack_answer_app, name="slack-answer")

# The reactive DB-queue drain subapp is assembled in
# ``teatree.cli.loop.drain_queue`` (imported at module top), same module-health
# split; its own dedicated `/loop` replaces the retired won-tick piggyback drain.
loop_app.add_typer(drain_queue_app, name="drain-queue")

# Prong C — the canonical atomic-claim CLI command lives in
# ``teatree.cli.loop.claim_next`` (split for the same module-health
# reason). Registered as a flat ``t3 loop claim-next``.
loop_app.command("claim-next")(claim_next_command)

# The read-only live loop-status view. Split off (same module-health
# reason) and registered as a flat ``t3 loop list``.
loop_app.command("list")(list_command)

# The standing-directive surface: ``t3 loop directives show|disable|enable``.
# ``show --json`` is the contract another harness reads to build its own delivery
# adapter; ``disable`` is the reachable off switch, ``--all`` the whole-feature kill.
loop_app.add_typer(directives_app, name="directives")

# The on-demand issue-marker reconciler: flat ``t3 loop reclaim-markers``.
# The sanctioned way to unjam stranded intake budget (raw SQL is classifier-blocked).
loop_app.command("reclaim-markers")(reclaim_markers_command)

# The DB-backed per-loop control plane: flat ``t3 loop
# pause/resume/disable <name>`` + ``t3 loop loop-state <name>``. Split
# off (same module-health reason) into ``teatree.cli.loop.state``.
register_loop_state(loop_app)

# The preset + weekly-schedule layer: ``t3 loop preset …`` and
# ``t3 loop schedule …`` (each a nested subgroup delegating to a management
# command), split into ``teatree.cli.loop.preset`` / ``…schedule``.
register_loop_preset(loop_app)
register_loop_cadence(loop_app)
register_loop_schedule(loop_app)
