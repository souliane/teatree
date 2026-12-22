"""The self-rescheduling mode-transition chain — side-effects only.

Mode resolution is entirely read-time: a scheduled switch costs zero writes and
zero tokens (the mask simply resolves differently once the clock crosses a
boundary). This chain handles the *side-effects* of a switch, and nothing the
resolution itself depends on — so if the chain is down, modes still switch on
time; only the notification / drain lags (fail-soft). One self-rescheduling
``preset_transitions`` job on the existing ``LOOPS_QUEUE`` (the
``usage_window_recovery`` pattern, NO OS cron, ~0 tokens idle) that on each fire:

1. posts ONE Slack line per switch when the resolved mode changed since the last stamp;
2. sends the owner ONE direct message on a switch by any route (a manual override, a
    schedule slot, a ``default_mode`` change) listing the loops whose effective on/off state
    differs from what the newly enabled preset says for them, and nothing when none does.
    Nothing is reaped: an override is a person's decision and only a person retracts it,
    so the boundary reports rather than resolves.

The transition stamp is internal runtime state kept in a ``ConfigSetting`` row
(no extra migration): the last-applied mode name. Fail-soft throughout — any error
is logged and the chain re-schedules.
"""

import datetime as dt
import logging
from typing import Any

from django.tasks import TaskResultStatus, task
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import ConfigSetting, Loop
from teatree.core.notify import NotifyKind, notify_user
from teatree.core.operator_auth.dashboard_link import dashboard_link
from teatree.loop.preset_resolution import ActivePreset, resolve_active_preset
from teatree.loops.enable_verdict import EnablePlanes
from teatree.task_queues import LOOPS_QUEUE
from teatree.types import AdminCardKind

logger = logging.getLogger(__name__)

TRANSITION_POLL_SECONDS = 60

#: Stamps the PRESET layer (override / schedule slot). Drives the deferred-question drain
#: and the one Slack line per switch, both of which are about the OWNER's reachability —
#: so it must not fire on a mode change the owner never made.
_STAMP_KEY = "loop_preset_transition_stamp"
#: Stamps the resolved MODE, which the preset layer cannot see: a ``default_mode`` change
#: moves the mask while ``resolve_active_preset`` returns the same ``None`` before and
#: after, so the reconcile chokepoint keyed on the preset stamp never fired.
#: Separate from :data:`_STAMP_KEY` on purpose — it drives the chain reconcile and the loops-off-the-preset message.
_MODE_STAMP_KEY = "loop_mode_transition_stamp"
#: Stamps the LAYER that chose the preset, so a person's override is told apart from the schedule moving.
_LAYER_STAMP_KEY = "loop_preset_layer_stamp"
_OVERRIDE = "override"


def apply_preset_transition(now: dt.datetime) -> dict[str, Any]:
    """Run one transition pass: reconcile chains, Slack line, and the owner's loops-off-the-preset message.

    Two stamps, because two different things change on different axes. The PRESET stamp
    gates the Slack line; the MODE stamp gates the chain reconcile, because membership
    follows the resolved mode and that moves on inputs the preset layer is blind to. The
    owner's message follows EITHER stamp: it is about the posture now in force, however it
    was reached.

    Idempotent: with nothing changed since the last stamps the pass is a no-op. Fail-soft
    — a side-effect failure is logged and never propagates (resolution is unaffected
    either way).
    """
    outcome: dict[str, Any] = {}

    current_mode = resolve_active_mode(now).name
    mode_changed = current_mode != _read_stamp(_MODE_STAMP_KEY)
    if mode_changed:
        _reconcile_timer_chains()
        _write_stamp(_MODE_STAMP_KEY, current_mode)
        outcome["reconciled"] = current_mode

    active = resolve_active_preset(now)
    current_name = active.preset.name if active is not None else ""
    layer, previous_layer = (active.layer if active is not None else ""), _read_stamp(_LAYER_STAMP_KEY)
    if layer != previous_layer:
        _write_stamp(_LAYER_STAMP_KEY, layer)
    # A layer that moved under an unchanged name is a person's override set or cleared over the same preset.
    preset_changed = current_name != _read_stamp(_STAMP_KEY) or (bool(previous_layer) and layer != previous_layer)
    if mode_changed or preset_changed:
        outcome["differs_from_preset"] = _notify_loops_differing_from_preset(now)
    if not preset_changed:
        outcome.setdefault("unchanged", 1)
        return outcome

    _post_switch_line(active, now, by_a_person=_OVERRIDE in {layer, previous_layer})
    _write_stamp(_STAMP_KEY, current_name)
    outcome["switched"] = current_name
    return outcome


def _reconcile_timer_chains() -> None:
    """Re-head / prune the loop-timer chains the switch just changed membership of.

    Chain membership follows the resolved MODE, so a switch that forces a loop ON leaves
    it driverless and one that masks a loop OFF leaves a chain to prune. The 5-minute
    reconcile chain would close both eventually; this 60s chain is the switch's own
    chokepoint, so the new membership takes effect at the switch. Fail-open — a
    reconcile failure never blocks the transition.
    """
    from teatree.loops.timer_reconciler import ensure_loop_timers

    try:
        ensure_loop_timers()
    except Exception as exc:  # noqa: BLE001 — reconciliation is best-effort; never block the transition
        logger.warning("preset-transition timer reconcile failed: %s", exc)


def _notify_loops_differing_from_preset(now: dt.datetime) -> int:
    """Tell the owner which loops are on or off differently from what the newly enabled preset says.

    "On or off" is the whole layering (hold, manual override, preset) — what the tick gates
    on — and "what the preset says" is the resolved preset's own answer for that loop. A
    loop that agrees is not listed, and when none differs nothing is sent. Returns how many
    loops differ.
    """
    try:
        planes = EnablePlanes.resolve(now)
        differing = [
            (name, planes.admits(name), planes.resolved.state_for(name))
            for name in Loop.objects.order_by("name").values_list("name", flat=True)
            if planes.admits(name) != planes.resolved.state_for(name)
        ]
        if not differing:
            return 0
        lines = [
            f"- {name.replace('_', ' ')}: {'on' if admitted else 'off'} now, the preset says "
            f"{'on' if preset_says else 'off'}."
            for name, admitted, preset_says in differing
        ]
        head = (
            f"Loop preset → {planes.resolved.name}. Loops that differ from the preset "
            f"(see the <{dashboard_link('dash:loops')}|loops page>):"
        )
        notify_user(
            "\n".join((head, *lines)),
            kind=NotifyKind.INFO,
            idempotency_key=f"loop_override_standing:{planes.resolved.name}:{now:%Y%m%d%H%M}",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
    except Exception:
        logger.warning("loops-off-the-preset message failed", exc_info=True)
        return 0
    return len(differing)


def _post_switch_line(active: ActivePreset | None, now: dt.datetime, *, by_a_person: bool = False) -> None:
    """Record the switch; when a person set or cleared the override, tell the admins on the factory-wide route."""
    if active is None:
        text, name = "Loops follow the default mode again.", "none"
    else:
        boundary = "" if active.until is None else f", until {timezone.localtime(active.until):%H:%M}"
        text, name = f"Loops now follow the {active.preset.name} preset{boundary}.", active.preset.name
    prefix = AdminCardKind.PRESET_CHANGE if by_a_person else "loop_preset_switch:"
    key = f"{prefix}{name}:{now:%Y%m%d%H%M}"
    try:
        notify_user(
            text,
            kind=NotifyKind.INFO,
            idempotency_key=key,
            audience=NotifyAudience.ADMIN_ESCALATION if by_a_person else NotifyAudience.INTERNAL,
            factory_wide=by_a_person,
        )
    except Exception:
        logger.debug("preset transition notify failed for key=%s", key, exc_info=True)


def _read_stamp(key: str) -> str:
    value = ConfigSetting.objects.get_effective(key)
    return value if isinstance(value, str) else ""


def _write_stamp(key: str, value: str) -> None:
    if value:
        ConfigSetting.objects.set_value(key, value)
    else:
        ConfigSetting.objects.clear(key)


def _pending() -> bool:
    return DBTaskResult.objects.filter(task_path=preset_transitions.module_path, status=TaskResultStatus.READY).exists()


@task(queue_name=LOOPS_QUEUE)
def preset_transitions() -> dict[str, Any]:
    """One transition fire: apply side-effects for any switch, then re-schedule this chain.

    Self-dedups first (another pending fire carries the chain), mirroring the
    ``usage_window_recovery`` contract so an at-least-once redelivery collapses to
    one. Always re-schedules, so the chain keeps polling for the next boundary.
    """
    if _pending():
        return {"deduped": 1}
    now = timezone.now()
    try:
        outcome = apply_preset_transition(now)
    except Exception:
        logger.warning("preset transition pass failed — will retry next fire", exc_info=True)
        outcome = {"error": 1}
    preset_transitions.using(run_after=timezone.now() + dt.timedelta(seconds=TRANSITION_POLL_SECONDS)).enqueue()
    return outcome


def ensure_preset_transitions_chain() -> None:
    """Seed the transition chain head if absent — self-perpetuating after (worker startup)."""
    if not _pending():
        preset_transitions.using(run_after=timezone.now() + dt.timedelta(seconds=TRANSITION_POLL_SECONDS)).enqueue()
