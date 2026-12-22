"""Self-heal detector for the Socket Mode listener heartbeat.

Split from the sibling ``self_heal`` module: the heartbeat is written by another
container (the Slack listener pod's WebSocket wait loop) into the
shared data mount, so reading and judging it is its own concern. The file format and
staleness bound live beside the writer in :mod:`teatree.backends.slack.listener_heartbeat`.

It measures each overlay's WEBSOCKET, not a sidecar: the stamp comes from inside a
connected overlay's own loop, so a dropped connection goes stale even while the
container keeps running.

An unreadable registry fails this check and the remaining doctor checks still run.
"""

import sys
import time

import typer

from teatree.backends.slack.listener_heartbeat import heartbeat_is_stale, read_heartbeat
from teatree.backends.slack.listener_state import LISTENER_SINGLETON, listener_handoff, listener_lock_path
from teatree.cli.slack.app_resolve import read_overlay_registry
from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.singleton import current_context, flock_is_held, read_holder


def _slack_overlays() -> list[str]:
    return sorted(
        name for name, block in read_overlay_registry(strict=True).items() if block.get("messaging_backend") == "slack"
    )


def _local_ready(overlays: list[str]) -> bool:
    if not overlays:
        return False
    path = listener_lock_path()
    local = current_context()
    holder = read_holder(path)
    if not local.pid_namespace or holder is None or holder.context != local or not holder.acquisition_id:
        return False
    beat = read_heartbeat()
    now = time.time()
    return (
        beat is not None
        and all(
            beat.acquisitions.get(overlay) == holder.acquisition_id and not heartbeat_is_stale(beat, overlay, now=now)
            for overlay in overlays
        )
        and flock_is_held(LISTENER_SINGLETON, pid_path=path)
        and read_holder(path) == holder
    )


def _pod_ready() -> bool:
    try:
        ensure_django()
        overlays = _slack_overlays()
        with listener_handoff(probe=True):
            ready = _local_ready(overlays)
    except Exception:  # noqa: BLE001 — the probe reports only its readiness
        ready = False
    if not ready:
        typer.echo("FAIL  The Slack listener in this pod is not ready.")
    return ready


def check_slack_listener_alive(*, local_pod: bool = False) -> bool:
    """FAIL when a configured Slack overlay's Socket Mode connection has gone silent.

    The ``teatree-slack-listener`` service holds one WebSocket per slack-enabled
    overlay and stamps that overlay in the heartbeat from inside its connected loop.
    An absent file or a stale stamp means no live event reaches that overlay; the
    inbox catch-up job then recovers its messages once a minute instead of in real
    time. A box with no Slack overlay passes.
    """
    if local_pod:
        return _pod_ready()
    try:
        overlays = _slack_overlays()
        beat = read_heartbeat()
        now = time.time()
    except Exception as exc:  # noqa: BLE001 — a self-heal probe must never crash the doctor run
        typer.echo(f"FAIL  Cannot check the Slack listener: {exc.__class__.__name__}: {exc}")
        return False
    alive = True
    for name in overlays:
        stamp = beat.stamp_for(name) if beat is not None else None
        if stamp is None:
            state = "has no heartbeat"
        elif heartbeat_is_stale(beat, name, now=now):
            state = f"heartbeat is stale ({int(now - stamp)}s old)"
        else:
            continue
        typer.echo(
            f"FAIL  Slack listener for {name} {state} — real-time Slack delivery is down and the inbox "
            "catch-up job is recovering messages once a minute. Check the Slack listener pod logs."
        )
        alive = False
    return alive


if __name__ == "__main__":
    sys.exit(0 if check_slack_listener_alive(local_pod=True) else 1)
