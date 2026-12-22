"""``t3 <overlay> gate <name> status|disable|enable`` — the per-gate kill-switches (self-rescue).

If a gate's detection ever misbehaves, ``t3 <overlay> gate <name> disable`` flips that gate's
DB-home kill-switch. Every read/write is a Django-free access of the canonical config DB through
the cold reader/writer, so the self-rescue stays runnable when the overlay machinery is wedged.
"""

import typer

SKILL_GATE_KEY = "skill_loading_gate_enabled"
SNAPSHOT_BASELINE_GATE_KEY = "snapshot_baseline_gate_enabled"
GATE_RELAXATION_GATE_KEY = "gate_relaxation_gate_enabled"
OUT_OF_BAND_MERGE_GATE_KEY = "out_of_band_merge_gate_enabled"
FOREIGN_BRANCH_PUSH_GATE_KEY = "foreign_branch_push_gate_enabled"
RAW_PID_KILL_GATE_KEY = "raw_pid_kill_gate_enabled"


def _gate_key_is_enabled(key: str) -> bool:
    """Resolve the DB-home ``<key>`` gate through its declared default.

    The per-gate kill-switches default True (enabled unless an explicit ``false``
    is recorded). Reads via the Django-free cold reader, so
    ``t3 <overlay> gate <name> status`` reports what the flipped hook sees.
    """
    from teatree.config import cold_reader

    return cold_reader.bool_setting(key)


def _write_gate_and_verify(key: str, *, enabled: bool) -> str:
    """Report the write cause, then verify the gate's own resolved value."""
    from teatree.config import cold_writer

    try:
        outcome = cold_writer.write_setting(key, enabled)
    except ValueError as exc:
        typer.echo(f"ERROR: `{key}` did NOT take: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if outcome.result is not cold_writer.WriteResult.WROTE:
        typer.echo(f"ERROR: `{key}` did NOT take at {outcome.db}: {outcome.detail}", err=True)
        raise typer.Exit(code=1)
    if _gate_key_is_enabled(key) != enabled:
        still = "ENABLED" if not enabled else "DISABLED"
        typer.echo(
            f"ERROR: `{key}` did NOT take — write landed at {outcome.db}, "
            f"but read-back says the gate is still {still}.",
            err=True,
        )
        raise typer.Exit(code=1)
    return outcome.db


def _attach_gate_commands(app: typer.Typer, *, key: str) -> None:
    """Register the ``status``/``disable``/``enable`` trio for ``key`` on ``app``."""

    @app.command(name="status", help="Show whether the gate is enabled.")
    def status() -> None:
        typer.echo("gate ENABLED" if _gate_key_is_enabled(key) else "gate DISABLED — no-op")

    @app.command(name="disable", help="Disable the gate (self-rescue from a lockout).")
    def disable() -> None:
        destination = _write_gate_and_verify(key, enabled=False)
        typer.echo(f"gate DISABLED — wrote `{key} = false` to {destination}")

    @app.command(name="enable", help="Re-enable the gate.")
    def enable() -> None:
        destination = _write_gate_and_verify(key, enabled=True)
        typer.echo(f"gate ENABLED — wrote `{key} = true` to {destination}")


def _register_keyed_gate(parent: typer.Typer, *, name: str, key: str, label: str) -> None:
    """Attach a ``status``/``disable``/``enable`` subgroup for ``[teatree] <key>``."""
    group = typer.Typer(no_args_is_help=True, help=f"{label} kill-switch (self-rescue).")
    _attach_gate_commands(group, key=key)
    parent.add_typer(group, name=name)


def register_gate_commands(overlay_app: typer.Typer) -> None:
    """Attach the ``gate`` subgroup of per-gate kill-switches."""
    gate_group = typer.Typer(
        no_args_is_help=True,
        help="Enforcement-gate kill-switches (self-rescue).",
    )

    _register_keyed_gate(
        gate_group,
        name="skill-loading",
        key=SKILL_GATE_KEY,
        label="Skill-loading gate",
    )

    _register_keyed_gate(
        gate_group,
        name="snapshot-baseline",
        key=SNAPSHOT_BASELINE_GATE_KEY,
        label="Snapshot-baseline attestation gate",
    )

    _register_keyed_gate(
        gate_group,
        name="gate-relaxation",
        key=GATE_RELAXATION_GATE_KEY,
        label="Anti-relaxation + tach-soundness gate",
    )

    _register_keyed_gate(
        gate_group,
        name="raw-merge",
        key=OUT_OF_BAND_MERGE_GATE_KEY,
        label="Out-of-band raw-merge gate",
    )

    _register_keyed_gate(
        gate_group,
        name="foreign-push",
        key=FOREIGN_BRANCH_PUSH_GATE_KEY,
        label="Foreign-branch push gate (never push onto a branch another author owns)",
    )

    _register_keyed_gate(
        gate_group,
        name="raw-pid-kill",
        key=RAW_PID_KILL_GATE_KEY,
        label="Raw-pid kill gate (signal a process only through safe-kill)",
    )

    overlay_app.add_typer(gate_group, name="gate")
