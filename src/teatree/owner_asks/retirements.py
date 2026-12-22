"""Fallbacks the work ledger replaces: each stays, visible, until the owner's decision and its evidence are recorded."""

import importlib.util
from dataclasses import dataclass
from typing import TypedDict


class RetirementDocument(TypedDict):
    fallback: str
    modules: list[str]
    state: str
    needs: str


def _importable(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:
        return False


@dataclass(frozen=True, slots=True)
class Retirement:
    fallback: str
    modules: tuple[str, ...]
    needs: str
    decision: str = ""
    evidence: str = ""

    @property
    def cleared(self) -> bool:
        return bool(self.decision and self.evidence)

    def document(self) -> RetirementDocument | None:
        if self.cleared:
            return None
        gone = not all(_importable(module) for module in self.modules)
        state = "breached" if gone else "held"
        return {"fallback": self.fallback, "modules": list(self.modules), "state": state, "needs": self.needs}


RETIREMENTS = (
    Retirement(
        "session-handover carrier",
        ("teatree.core.handover",),
        "write-through and flush parity proven, then the owner's decision",
    ),
    Retirement(
        "attended loop election",
        ("teatree.cli.loop.owner",),
        "seven measured days of the coordinator owning the board, then the owner's decision",
    ),
)


def pending() -> list[RetirementDocument]:
    return [row for retirement in RETIREMENTS if (row := retirement.document())]
