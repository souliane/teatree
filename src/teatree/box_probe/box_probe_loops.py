from django.utils import timezone

from teatree.box_probe.box_probe_rows import Row, State
from teatree.box_probe.loop_drift import DriftedLoops, OrderedOff, drifted_loops, ordered_off_loops
from teatree.loops.enable_verdict import EnablePlanes
from teatree.loops.live import build_report
from teatree.ops.models.owner_ask_vocabulary import order_named

LOOP_PRESETS_CHECK = "loop-presets"


def loops_row() -> Row:
    loops = build_report().mini_loops
    if not loops:
        return Row("loops", State.RED, "no mini-loop is registered, so the box does nothing on its own")
    held = [loop.name for loop in loops if not loop.admitted]
    admitted = f"{len(loops) - len(held)} of {len(loops)} mini-loop(s) admitted"
    if not held:
        return Row("loops", State.OK, admitted)
    held_off = f"held off: {', '.join(held)}"
    if len(held) == len(loops):
        return Row("loops", State.WARN, f"{admitted}, so the box does nothing on its own; {held_off}")
    return Row("loops", State.OK, f"{admitted}; {held_off}")


def _drift_note(drift: DriftedLoops) -> str:
    return (
        f"{', '.join(drift.names)} held off by the stored '{drift.posture}' preset though the shipped one switches it "
        f"on: `t3 loop preset apply-shipped {drift.posture}` sets the stored mask to the shipped one, "
        f"`t3 loop preset edit {drift.posture} --set <loop>=on` switches one loop on"
    )


def _order_note(order: OrderedOff) -> str:
    lift = order.expected_lift_at
    timing = f"expected lift at {lift:%Y-%m-%d %H:%M} UTC" if lift else "no lift time set"
    detail = f"{order.name} is off by the owner's {order_named(order.set_at)} ({timing})"
    if order.reason:
        detail += f' — "{order.reason}"'
    if order.needs_reminder:
        detail += (
            f". The loop is past due. Ask the owner whether to lift it with `t3 loop override {order.name} clear`."
        )
    return detail


def loop_presets_row() -> Row:
    now = timezone.now()
    planes = EnablePlanes.resolve(now)
    drift = drifted_loops(planes)
    orders = ordered_off_loops(planes, now)
    if not drift.names and not orders:
        return Row(LOOP_PRESETS_CHECK, State.OK, f"no unexplained loop pauses in the '{drift.posture}' preset")
    notes = [*([_drift_note(drift)] if drift.names else []), *(_order_note(order) for order in orders)]
    state = State.WARN if drift.names or any(order.needs_reminder for order in orders) else State.OK
    return Row(LOOP_PRESETS_CHECK, state, "; ".join(notes))
