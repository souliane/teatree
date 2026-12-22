"""Preview an eligible route without opening a harness or starting a run."""

import logging
from collections.abc import Sequence

from teatree.agents.dispatch_selection import DispatchRequest
from teatree.agents.harness_dispatch import select_dispatch_route
from teatree.agents.harness_registry import NoAvailableHarnessError
from teatree.agents.skill_bundle import configured_lifecycle_skill
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.stall_escalation import RecoveryRoute

logger = logging.getLogger(__name__)


def alternative(ticket: Ticket, phase: str, task: Task | None, attempts: Sequence[TaskAttempt]) -> RecoveryRoute:
    try:
        if task is not None and not attempts:
            attempts = list(task.attempts.order_by("pk"))
        newest = attempts[-1] if attempts else None
        skills = list(dict.fromkeys([*newest.skills_loaded, newest.route_source_skill])) if newest else []
        if not any(skills):
            skills = [configured_lifecycle_skill(phase)]
        tried = frozenset((a.selected_harness, a.selected_model) for a in attempts if a.error_fingerprint)
        selected = select_dispatch_route(
            DispatchRequest(task, phase, skills, overlay=ticket.overlay or None, confirmed=True), tried=tried
        )
        if selected.pair not in tried and (not selected.default or any(harness for harness, _ in tried)):
            return RecoveryRoute(candidate=selected.pair)
    except NoAvailableHarnessError as exc:
        return RecoveryRoute(unavailable="; ".join(map(str, exc.rejected)))
    except Exception as exc:
        logger.debug("Could not read the recovery route of ticket %s", ticket.pk, exc_info=True)
        return RecoveryRoute(unread=f"{type(exc).__name__}: {exc}")
    return RecoveryRoute()
