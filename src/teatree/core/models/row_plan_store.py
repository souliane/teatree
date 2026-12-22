"""The plan of a loop row whose own store decides it, instead of a ``PlanArtifact`` or a skip marker written by hand."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core.forge_url import umbrella_row

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket


@dataclass(frozen=True, slots=True)
class RowPlanStore:
    decided: Callable[[int], bool | None]
    remedy: Callable[[int], str]


#: A kind of loop row (its anchor fragment before ``=``) -> its store: ``decided`` answers ``True`` planned, ``False``
#: not planned, ``None`` a row the store does not know (the generic check then decides); ``remedy`` says what plans it.
ROW_PLAN_STORES: dict[str, RowPlanStore] = {}


def register_row_plans(kind: str, decided: Callable[[int], bool | None], remedy: Callable[[int], str]) -> None:
    ROW_PLAN_STORES[kind] = RowPlanStore(decided, remedy)


def _row_store(ticket: "Ticket") -> tuple[RowPlanStore, int] | None:
    kind, key = umbrella_row(ticket.issue_url)
    store = ROW_PLAN_STORES.get(kind)
    return (store, int(key)) if store is not None and key.isascii() and key.isdecimal() else None


def row_plan_verdict(ticket: "Ticket") -> bool | None:
    found = _row_store(ticket)
    return found[0].decided(found[1]) if found is not None else None


def row_plan_gap(ticket: "Ticket") -> str | None:
    """Why *ticket*'s row is unplanned and what plans it, in its store's words; ``None`` unless its store says so."""
    found = _row_store(ticket)
    if found is None or found[0].decided(found[1]) is not False:
        return None
    return (
        "this row's own store has not decided a plan, so a PlanArtifact or skip-planning recorded on it decides "
        f"nothing. {found[0].remedy(found[1])}"
    )
