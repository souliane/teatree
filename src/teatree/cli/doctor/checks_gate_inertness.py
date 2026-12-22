"""`t3 doctor` gate checks: a gate merged and never fired, and a gate setting changed behind the ledger.

The first is the feature twin of ``_check_shipped_seed_inertness``, and it echoes the same half: only
FAULTS, because a gate the owner deliberately staged is doing exactly what staging it asked
for, and a check that reports those every hour is one people learn to ignore. The full
report, notes included, is ``t3 <overlay> config_setting inert``.

The second compares each setting the owner decides with the ledger of its sanctioned writes, and leaves a mismatch
as one open critical health issue the agent cannot dismiss (``teatree.core.gates.gate_settings_tamper``).
"""

from importlib import import_module

import typer
from django.db import DatabaseError

_IDENTITY_LIMIT = (
    "INFO  The gate-settings check names the writer from the session environment: a write that removes or "
    "overrides it is recorded as the owner's and is not flagged."
)


def _check_gate_settings_untampered() -> None:
    """Report what the owner channel does not explain, and let the owner's own terminal set the baseline."""
    tamper = import_module("teatree.core.gates.gate_settings_tamper")
    try:
        if not tamper.acting_as_agent():
            for key in tamper.attest_current_settings():
                typer.echo(f"INFO  Owner channel attested {key} as the baseline owner-decided setting.")
        import_module("teatree.core.factory.operational_health").reconcile_health()
        findings = tamper.tampered_gate_settings()
        forged = tamper.forged_human_escapes()
    except DatabaseError as exc:
        typer.echo(f"WARN  Gate-settings check could not read the store: {exc.__class__.__name__}: {exc}")
        return
    for finding in findings:
        typer.echo(f"FAIL  Gate setting changed outside the owner channel: {finding.line}")
    for row in forged:
        typer.echo(f"FAIL  Human escape grant {row.pk} for {row.gate} has no answered owner card behind it.")
    if findings or forged:
        typer.echo("FAIL  Re-set the intended value from your own terminal to record it as your decision.")
    typer.echo(_IDENTITY_LIMIT)


def _check_gates_shipped_inert() -> None:
    """Name every gate that is off everywhere and has produced no evidence of ever running.

    Surfacing-only — it never gates the exit code, like the sibling ORM-reading advisories,
    because what to do about an inert gate stays an owner decision. Crash-proof: any error
    degrades to one WARN line so one broken probe cannot hide every other finding.
    """
    from teatree.core.factory.feature_inertness import feature_inertness

    _check_gate_settings_untampered()
    try:
        faults = [finding for finding in feature_inertness() if finding.is_fault]
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        typer.echo(f"WARN  Feature-inertness check crashed: {exc.__class__.__name__}: {exc}")
        return
    if not faults:
        return
    for finding in faults:
        typer.echo(f"WARN  Gate shipped inert: {finding.label}")
    typer.echo("WARN  Run `t3 <overlay> config_setting inert` for the full report, including the staged ones.")
