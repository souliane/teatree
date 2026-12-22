"""Which folders a dispatched run is told and granted: where it works, and the clones a plan only reads."""

from pathlib import Path

from teatree.agent_sandbox.grants import GrantBook
from teatree.agent_sandbox.own_places import OwnPlaces
from teatree.core.intake.ticket_checkout import planning_clones
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task
from teatree.utils.git_containment.keying import checkouts_root


def clones_a_plan_reads(task: Task, checkouts: tuple[str, ...]) -> tuple[Path, ...]:
    """A plan written before its ticket has a checkout reads the clone of every repository the ticket may change."""
    unplanned = normalize_phase(task.phase) == "planning" and not checkouts
    return tuple(planning_clones(task.ticket).values()) if unplanned else ()


def grant_the_runs_places(grants: GrantBook, token: str, cwd: Path) -> None:
    """The run's grant names where it starts and every folder it may write, so the worker serves it there."""
    for place in {cwd, *OwnPlaces(checkouts_root().resolve(), cwd).writable()}:
        grants.add_checkout(token, place)
