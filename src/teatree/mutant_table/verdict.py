from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum

from teatree.quality.kill_matrix import KillRow


class Reason(StrEnum):
    NO_ROW = "has no row in the mutant table"
    UNMEASURED = "was not measured"
    KILLS_NOTHING = "kills no mutant"
    PINNED = "kills only mutants other tests also kill"


@dataclass(frozen=True, slots=True)
class Listing:
    node: str
    reason: Reason
    pinned_by: tuple[str, ...] = ()

    def render(self) -> str:
        pins = f" — pinned by {', '.join(self.pinned_by)}" if self.pinned_by else ""
        return f"{self.node}: {self.reason}{pins}"


def listings(rows: Sequence[KillRow], added: Sequence[str], *, justified: Collection[str]) -> list[Listing]:
    by_node = {row.node: row for row in rows}
    listed: list[Listing] = []
    for node in sorted(set(added) - set(justified)):
        row = by_node.get(node)
        if row is None:
            listed.append(Listing(node, Reason.NO_ROW))
        elif not row.measured:
            listed.append(Listing(node, Reason.UNMEASURED))
        elif row.zero_kills:
            listed.append(Listing(node, Reason.KILLS_NOTHING))
        elif pinned_by := _pinned_by(row, rows):
            listed.append(Listing(node, Reason.PINNED, pinned_by))
    return listed


def _pinned_by(row: KillRow, rows: Sequence[KillRow]) -> tuple[str, ...]:
    others = [other for other in rows if other.node != row.node and other.measured]
    if not set(row.killed) <= {mutant for other in others for mutant in other.killed}:
        return ()
    return tuple(sorted(other.node for other in others if set(other.killed) & set(row.killed)))
