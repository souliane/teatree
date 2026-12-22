"""``check_*`` probe for the metered-lane unknown the governor cannot resolve.

Registered overlays can disagree on ``agent_harness``, so the lane differs per overlay while
``agent_admission_verdict`` probes the box ONCE per drain — deliberately, since N per-overlay
verdicts would each carry their own headroom and double-admit. The split is REPORTED rather
than guessed.

The probe is advisory, like every sibling in :mod:`~teatree.cli.doctor.checks_admission_pressure`:
reddening the run on it would train the operator to ignore a red run. It is crash-proof and
degrades to silence.
"""

import typer


def check_overlay_harness_agreement() -> bool:
    """WARN when registered overlays disagree on ``agent_harness``.

    ``agent_admission_verdict`` is ONE probe per drain and holds the seat bookkeeping, so
    a per-overlay lane is out of scope by design — N verdicts would each carry their own
    headroom and double-admit. What is NOT acceptable is being quietly wrong about it, so
    a split fleet is named: the whole-box budget then describes only whichever lane the
    global provider pin resolves to.
    """
    try:
        by_overlay = _harness_by_overlay()
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        typer.echo(f"WARN  Overlay-harness agreement check crashed: {exc.__class__.__name__}: {exc}")
        return True
    if len(set(by_overlay.values())) <= 1:
        return True
    split = ", ".join(f"{overlay}={harness}" for overlay, harness in sorted(by_overlay.items()))
    typer.echo(
        f"WARN  Registered overlays disagree on their agent harness ({split}) — the admission "
        "governor resolves ONE dispatch lane per probe, so its token budget describes only the "
        "lane the global `agent_harness_provider` pin names.",
    )
    return True


def _harness_by_overlay() -> dict[str, str]:
    """``{overlay: agent_harness}`` for every registered overlay — the split's own evidence."""
    from teatree.config import get_effective_settings
    from teatree.core.overlay_loader import get_all_overlays

    return {name: str(get_effective_settings(name).agent_harness) for name in get_all_overlays()}


__all__ = ["check_overlay_harness_agreement"]
