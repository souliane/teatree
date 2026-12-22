"""``t3 slack listen`` — run the Socket Mode receiver for Slack events."""

import logging
import traceback
from pathlib import Path
from typing import cast

import typer

from teatree.backends.slack.listener_state import listener_lock_path, listener_singleton
from teatree.backends.slack.receiver import (
    ListenerCallbacks,
    QueuePaths,
    default_queue_path,
    default_reactions_queue_path,
    run_listener,
)
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError, OnBehalfSlackEgress
from teatree.core.runtime_host import require_kubernetes
from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.secrets import read_pass
from teatree.utils.singleton import AlreadyRunningError, read_holder, read_pid, singleton

slack_app = typer.Typer(name="slack", help="Slack integration commands.", no_args_is_help=True)

# 2, not 1: a crashing drain (Django boot failure, a DB error) also exits 1 with EMPTY
# stdout, byte-identical to the old empty-queue signal, so 1 is the crash signature and
# the quiet-box read had to move off it. NOTE: click also uses 2 for a usage error.
EMPTY_QUEUE_EXIT_CODE = 2
# 3: distinct from both the empty queue (2) and the crash signature (1), so a drain that
# could not run at all can never borrow a code the watchdog reads as healthy.
DRAIN_FAILED_EXIT_CODE = 3
DRAIN_FAILED_NOTICE = "ERROR slack drain could not run"


def _resolve_overlays(restrict: str) -> list[tuple[str, str, str]]:
    from teatree.config import cold_reader

    registry = cold_reader.mapping_setting("overlays")
    result: list[tuple[str, str, str]] = []
    for name, overlay_cfg in registry.items():
        if restrict and name != restrict:
            continue
        if not isinstance(overlay_cfg, dict):
            continue
        cfg = cast("dict[str, object]", overlay_cfg)
        if cfg.get("messaging_backend") != "slack":
            continue
        token_ref = cfg.get("slack_token_ref", "")
        if not token_ref:
            continue
        bot_token = read_pass(f"{token_ref}-bot")
        app_token = read_pass(f"{token_ref}-app")
        if bot_token and app_token:
            result.append((name, app_token, bot_token))
        else:
            typer.echo(f"WARN  {name}: missing bot or app token in pass at {token_ref}")
    return result


def _answer_click(overlay: str, payload: dict) -> None:
    """Record a tapped owner-question option; the receiver has already acknowledged the envelope."""
    from teatree.loop.question_click import answer_from_click

    backend = messaging_from_overlay(overlay or None)
    if backend is None:
        logging.getLogger(__name__).warning("No slack backend for overlay %r — a button tap was dropped", overlay)
        return
    if _answered_as_checklist_click(payload):
        return
    answer_from_click(payload, backend=backend)


def _answered_as_checklist_click(payload: dict) -> bool:
    """A ``checklist:`` checkbox click never reaches the card answerer; nothing renders a checklist: dropped."""
    from teatree.core.publishing.slack_blocks import is_checklist_click

    if not is_checklist_click(payload):
        return False
    logging.getLogger(__name__).warning("No overlay renders this checklist, so a checkbox click was dropped")
    return True


@slack_app.command("listen")
def listen_command(
    *,
    overlay: str = typer.Option("", "--overlay", help="Restrict to a single overlay (default: all)."),
    queue_file: Path = typer.Option(
        None,
        "--queue-file",
        help="Override the event queue path (test hook).",
    ),
) -> None:
    """Run the Socket Mode receiver for all (or one) slack-enabled overlays.

    Maintains one WebSocket per overlay, writes events to a JSONL queue
    file that the worker's mention scanner drains, records each DM and wakes the
    answer cycle, and on every ``hello`` replays what Slack holds since the
    listener was last alive. Runs until SIGTERM or SIGINT, in a Kubernetes pod only.
    """
    require_kubernetes()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s %(name)s %(message)s",
    )
    # Bootstrap Django so the per-event wake callback can enqueue onto the task DB.
    ensure_django()
    from teatree.core.factory.dropped_admin_line import record_dropped_admin_line
    from teatree.loops.slack_inbound import admits_slack_input, catch_up_on_connect, record_and_wake_slack_answer

    try:
        with listener_singleton() as lock_path:
            holder = read_holder(lock_path)
            if holder is None or not holder.acquisition_id:
                typer.echo("ERROR Cannot verify the Slack receiver lock")
                raise typer.Exit(code=1)
            overlays = _resolve_overlays(overlay)
            if not overlays:
                typer.echo("ERROR No slack-enabled overlays found in the DB overlays registry")
                raise typer.Exit(code=1)
            for name, _app, _bot in overlays:
                typer.echo(f"OK    Listening on {name}")
            paths = QueuePaths(events=queue_file or default_queue_path(), reactions=default_reactions_queue_path())
            run_listener(
                overlays,
                paths=paths,
                callbacks=ListenerCallbacks(
                    on_event=record_and_wake_slack_answer,
                    on_action=_answer_click,
                    on_dropped=record_dropped_admin_line,
                    admits=admits_slack_input,
                ),
                on_connect=catch_up_on_connect,
                acquisition_id=holder.acquisition_id,
            )
    except AlreadyRunningError as exc:
        typer.echo(f"WARN  {exc} Stop it before starting another.")
        raise typer.Exit(code=1) from None


@slack_app.command("check")
def check_command() -> None:
    """Drain the event queue, ack with 👀, and print new user messages.

    Reads the JSONL queue written by ``t3 slack listen``, filters for
    user messages (ignoring bot posts), reacts with ``eyes`` on each
    to signal the bot has seen it, then prints each as a JSON line.
    Returns exit code 0 when messages were found, EMPTY_QUEUE_EXIT_CODE when
    the queue was empty. Designed to be called from a fast cron (every 30s).

    Exit code 2 (not 1) for the empty-queue case is deliberate: a crashing
    drain (Django boot failure, a DB error) also exits 1 with empty stdout —
    byte-identical to the old "empty queue" signal — so a caller polling on
    "rc=1 and no stdout" could not tell a healthy quiet box from a crash. 2
    is unambiguous, and preferred over an ``EMPTY`` stdout sentinel: stdout
    is already the message channel, and a sentinel would need filtering by
    every future consumer.

    A direct message from anyone but the overlay's configured owner is dropped silently:
    never printed, never acknowledged.

    A singleton guard serialises the drain: the 30s cron can double-fire and
    two concurrent drains would ack the same mentions twice, so a second drain
    stands down (exit 0) while the first holds the lock.

    A drain that could not run at all exits ``DRAIN_FAILED_EXIT_CODE`` and names
    its refusal on stderr. The deploy watchdog records the empty queue as healthy,
    so a failure that borrowed that exit code made the wedge invisible.
    """
    try:
        drain_pid = default_queue_path().with_name("slack-drain.pid")
        with singleton("slack-drain", pid_path=drain_pid):
            _drain_and_emit()
    except AlreadyRunningError:
        typer.echo("Another slack drain is in progress; standing down.", err=True)
        raise typer.Exit(code=0) from None
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 — the refusal must cover failures nobody enumerated.
        typer.echo(f"{DRAIN_FAILED_NOTICE}: {exc!r}\n{traceback.format_exc()}", err=True)
        raise typer.Exit(code=DRAIN_FAILED_EXIT_CODE) from None


def _is_foreign_dm(event: dict, overlay: str) -> bool:
    if event.get("channel_type") != "im":
        return False
    ensure_django()
    from teatree.loop.owner_identity import asker_level
    from teatree.types import AskerLevel

    return asker_level(event.get("user"), messaging_from_overlay(overlay or None)) is not AskerLevel.ADMIN


def _is_answer_cycle_message(event: dict, overlay: str) -> bool:
    ensure_django()
    from teatree.loop.scanners.slack_dm_recorder import is_answer_cycle_message

    return is_answer_cycle_message(event, messaging_from_overlay(overlay or None))


def _drain_and_emit() -> None:
    """Drain the queue once, ack each user message, and emit them as JSON lines."""
    import json

    from teatree.backends.slack.receiver import commit_drain, drain_event_queue

    events = drain_event_queue()
    messages: list[dict[str, str]] = []
    for entry in events:
        event = entry.get("event", {})
        if not isinstance(event, dict):
            continue
        if event.get("bot_id") or event.get("subtype"):
            continue
        text = event.get("text", "")
        user = event.get("user", "")
        overlay = entry.get("overlay", "")
        if text and user:
            if not _is_answer_cycle_message(event, overlay) or _is_foreign_dm(event, overlay):
                continue
            channel = event.get("channel", "")
            ts = event.get("ts", "")
            messages.append({"overlay": overlay, "user": user, "text": text, "ts": ts, "channel": channel})
    if not messages:
        # Nothing actionable to emit, but the drained file must still be
        # discarded so empty/bot-only events don't replay on every drain.
        commit_drain()
        raise typer.Exit(code=EMPTY_QUEUE_EXIT_CODE)
    _ack_messages(messages)
    # Discard the backing file only after acking — a crash before this point
    # leaves it for the next drain to recover (Slack never retries mentions).
    commit_drain()
    for msg in messages:
        typer.echo(json.dumps(msg))


def _ack_messages(messages: list[dict[str, str]]) -> None:
    """React with 👀 on each inbound user message through the on-behalf egress.

    Each drained message is the user's own inbound DM/mention, so the
    egress classifies it self-DM and the :eyes: ack stays ungated (the same
    ``route_token`` self branch). Routing it through the one egress
    keeps every reaction under one classifier instead of a raw personal-xoxp
    ``reactions.add``. A reaction that fails (transport, auth gap, or a
    colleague-channel mention now correctly gated) is logged and skipped —
    the fast cron must not break the whole tick on one ack.
    """
    ensure_django()
    for msg in messages:
        overlay = msg.get("overlay", "")
        channel = msg.get("channel", "")
        ts = msg.get("ts", "")
        backend = messaging_from_overlay(overlay or None)
        if backend is None:
            logging.getLogger(__name__).warning("No slack backend for overlay %r — skipping :eyes: ack", overlay)
            continue
        try:
            OnBehalfSlackEgress(backend).react(
                channel=channel,
                ts=ts,
                emoji="eyes",
                target=channel,
                action="slack_check_ack",
                destination=channel,
            )
        except OnBehalfPostBlockedError as blocked:
            logging.getLogger(__name__).warning("Skipping gated :eyes: ack on %s/%s: %s", channel, ts, blocked)
        except Exception as exc:  # noqa: BLE001 — a single ack failure must not break the cron tick.
            logging.getLogger(__name__).warning("Skipping :eyes: ack on %s/%s: %s", channel, ts, exc)


@slack_app.command("react")
def react_command(
    channel: str = typer.Argument(..., help="Slack channel id (e.g. `D…` for a DM, `C…` for a channel)."),
    ts: str = typer.Argument(..., help="Message timestamp (e.g. `1700000000.000100`)."),
    emoji: str = typer.Argument(..., help="Emoji name without colons (e.g. `eyes`, `white_check_mark`)."),
    overlay: str = typer.Option("", "--overlay", help="Overlay whose Slack credentials route the reaction."),
) -> None:
    """Add *emoji* to ``(channel, ts)`` through the on-behalf egress.

    Routes through :class:`OnBehalfSlackEgress` on the route-aware backend:
    a reaction on the user's own DM stays ungated, a reaction on a colleague
    or channel message is gated+audited under the on-behalf discipline. The
    backend resolves from ``--overlay`` or ``T3_OVERLAY_NAME``.

    Exit codes:

    - ``0`` — success (including the idempotent ``already_reacted`` case).
    - ``1`` — no slack backend resolvable, OR the colleague-surface reaction
        is blocked by the active posture (the message names the
        ``t3 review approve-on-behalf`` satisfier), OR Slack rejected the
        call (``missing_scope``, ``not_in_channel``, …).
    """
    ensure_django()
    backend = messaging_from_overlay(overlay or None)
    if backend is None:
        typer.echo("ERROR No slack backend resolvable — set --overlay or T3_OVERLAY_NAME.")
        raise typer.Exit(code=1)
    try:
        response = OnBehalfSlackEgress(backend).react(
            channel=channel,
            ts=ts,
            emoji=emoji,
            target=channel,
            action="adhoc_slack_react",
            destination=channel,
        )
    except OnBehalfPostBlockedError as blocked:
        typer.echo(f"ERROR {blocked}")
        raise typer.Exit(code=1) from blocked
    error = str(response.get("error") or "")
    if response.get("ok") or error == "already_reacted":
        typer.echo(f"OK    Reacted :{emoji}: on {channel}/{ts}")
        return
    typer.echo(f"ERROR reactions.add failed for {channel}/{ts}: {error or 'unknown_error'}")
    raise typer.Exit(code=1)


@slack_app.command("status")
def status_command() -> None:
    """Check if the Socket Mode listener is running."""
    pid = read_pid(listener_lock_path())
    if pid is None:
        typer.echo("Listener: not running")
        raise typer.Exit(code=1)
    typer.echo(f"Listener: running (PID {pid})")
