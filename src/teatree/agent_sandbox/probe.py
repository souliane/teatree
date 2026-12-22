"""The box probe's agent-isolation row: what the self-check found when it ran from inside a real run pod."""

import os
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from django.utils import timezone

from teatree.agent_sandbox import demand
from teatree.agent_sandbox.bridge import BRIDGE_DIR_SETTING, BridgeConfig
from teatree.agent_sandbox.client import WAIT_SETTING, start_directory
from teatree.agent_sandbox.dispatch import SlotSeats
from teatree.agent_sandbox.placement import CaptureLimits, NoIdleSlotError, RunLostError, RunRefusedError
from teatree.box_probe.box_probe_rows import Row, State
from teatree.ops.models import RunGrantDelivery

CHECK = "agent-isolation"
GRANT_CHECK = "agent-grant"
GRANT_WINDOW = timedelta(hours=24)
NAMED_TASKS = 5
SELF_CHECK_TARGET = "self-check"
PROBE_WAIT_SECONDS = 30.0
OK_PREFIX = "OK "
RED_PREFIX = "RED "
OUTPUT_TAIL_BYTES = 400


def _no_verdict(reason: str) -> Row:
    return Row(CHECK, State.WARN, f"no verdict on whether an agent run is isolated: {reason}")


def _verdict(status: int, text: str) -> Row:
    lines = text.splitlines()
    failed = [line.removeprefix(RED_PREFIX) for line in lines if line.startswith(RED_PREFIX)]
    passed = [line for line in lines if line.startswith(OK_PREFIX)]
    if failed:
        return Row(CHECK, State.RED, "a run pod " + "; ".join(failed))
    if status != 0 or not passed:
        return _no_verdict(
            f"the self-check exited {status} after {len(passed)} passing check(s): {text.strip()[-OUTPUT_TAIL_BYTES:]}"
        )
    return Row(CHECK, State.OK, f"{len(passed)} checks passed inside a run pod")


def agent_isolation_row(env: Mapping[str, str] | None = None) -> Row:
    source = os.environ if env is None else env
    if demand.run_places(source) is None:
        return Row(CHECK, State.WARN, "only the worker can launch the isolation probe")
    wait = float(source.get(WAIT_SETTING, PROBE_WAIT_SECONDS))
    try:
        status, text = SlotSeats.capture(
            [SELF_CHECK_TARGET],
            cwd=start_directory(source),
            limits=CaptureLimits(wait),
            env={BRIDGE_DIR_SETTING: str(BridgeConfig.from_env(source).directory)},
            environ=source,
        )
    except (NoIdleSlotError, RunLostError, RunRefusedError) as exc:
        return _no_verdict(str(exc))
    return _verdict(status, text)


def _utc_clock(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%H:%M} UTC"


def grant_delivery_row() -> Row:
    since = timezone.now() - GRANT_WINDOW
    defects = RunGrantDelivery.objects.defects_since(since)
    if defects.exists():
        newest_first = dict.fromkeys(defects.order_by("-recorded_at", "-pk").values_list("task_id", flat=True))
        shown = ", ".join(str(task) for task in list(newest_first)[:NAMED_TASKS])
        return Row(
            GRANT_CHECK,
            State.RED,
            f"{defects.count()} dispatch(es) in 24h started or ended without a grant: tasks {shown}",
        )
    delivered = RunGrantDelivery.objects.occurred_since(RunGrantDelivery.Outcome.DELIVERED, since)
    newest_wait = RunGrantDelivery.objects.newest(RunGrantDelivery.Outcome.DEFERRED, since)
    newest_delivery = RunGrantDelivery.objects.newest(RunGrantDelivery.Outcome.DELIVERED, since)
    if newest_wait is not None and newest_delivery is None:
        deferred = RunGrantDelivery.objects.occurred_since(RunGrantDelivery.Outcome.DEFERRED, since)
        return Row(
            GRANT_CHECK,
            State.RED,
            f"{deferred.count()} dispatch(es) in 24h waited for a grant and none was delivered: "
            "the bridge is not serving",
        )
    if newest_wait is not None and newest_delivery is not None and newest_wait > newest_delivery:
        return Row(
            GRANT_CHECK,
            State.RED,
            f"the newest wait for a grant ({_utc_clock(newest_wait)}) is after the newest delivery "
            f"({_utc_clock(newest_delivery)}): grants stopped arriving",
        )
    return Row(GRANT_CHECK, State.OK, f"{delivered.count()} dispatches delivered their grant in 24h, none without")


def agent_sandbox_rows() -> list[Row]:
    return [agent_isolation_row(), grant_delivery_row()]
