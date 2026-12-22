"""The rows about work that should be moving: idle started tickets, stalled owner asks and red own merge requests."""

import datetime as dt
import logging

from django.db import DatabaseError

from teatree.agents.coordinator_heartbeat import heartbeat_now
from teatree.box_probe.box_probe_rows import (
    COORDINATOR_CHECK,
    OWNER_ASK_STALLED_CHECK,
    RED_OWN_MR_CHECK,
    STARTED_TICKETS_CHECK,
    Row,
    State,
)
from teatree.core.models import OwnMrStatus
from teatree.owner_asks import stall
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets.report import idle_summary

logger = logging.getLogger(__name__)


def started_tickets_row() -> Row:
    """RED past the alert age: an idle ticket leaves the factory usable."""
    try:
        summary = idle_summary()
    except Exception as exc:
        logger.exception("Started-ticket scan failed")
        return Row(STARTED_TICKETS_CHECK, State.WARN, f"the tickets could not be read ({exc!r})")
    if summary.alarming:
        return Row(STARTED_TICKETS_CHECK, State.RED, summary.describe())
    return Row(STARTED_TICKETS_CHECK, State.OK if summary.all_accounted_for else State.WARN, summary.describe())


def owner_ask_stalled_rows(now: dt.datetime | None = None) -> list[Row]:
    """One RED row per stalled ask: a stalled ask leaves the box usable."""
    try:
        return [Row(OWNER_ASK_STALLED_CHECK, State.RED, found.describe()) for found in stall.stalled(now)]
    except Exception as exc:
        logger.exception("Owner-ask stall scan failed")
        return [Row(OWNER_ASK_STALLED_CHECK, State.WARN, f"the asks could not be read ({type(exc).__name__})")]


def red_own_mr_row() -> Row:
    """RED while a red own merge request has no fix round or owner card."""
    try:
        stuck = [row.summary() for row in OwnMrStatus.objects.stuck()]
        recorded = OwnMrStatus.objects.current().count()
        red = OwnMrStatus.objects.red().count()
    except DatabaseError as exc:
        logger.exception("Own merge request status read failed")
        return Row(RED_OWN_MR_CHECK, State.WARN, f"the record could not be read ({type(exc).__name__})")
    if stuck:
        return Row(RED_OWN_MR_CHECK, State.RED, "; ".join(stuck))
    return Row(RED_OWN_MR_CHECK, State.OK, f"{recorded} open own merge request(s) recorded, {red} red, none stuck")


def coordinator_row() -> Row:
    """WARN while the resident coordinator is stale, still queued or absent: a message then takes the task path."""
    try:
        heartbeat = heartbeat_now(FACTORY_OVERLAY)
    except Exception as exc:
        logger.exception("Coordinator heartbeat read failed")
        return Row(COORDINATOR_CHECK, State.WARN, f"the heartbeat could not be read ({type(exc).__name__})")
    if heartbeat.seat is None and heartbeat.queued is None:
        return Row(COORDINATOR_CHECK, State.WARN, f"no resident coordinator holds the seat; {heartbeat.line()}")
    if heartbeat.seat is None:
        return Row(COORDINATOR_CHECK, State.WARN, heartbeat.line())
    return Row(COORDINATOR_CHECK, State.WARN if heartbeat.stale else State.OK, heartbeat.line())


def work_rows() -> list[Row]:
    return [started_tickets_row(), *owner_ask_stalled_rows(), red_own_mr_row(), coordinator_row()]
