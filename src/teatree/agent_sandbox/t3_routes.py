"""Which route a `t3` command takes from an agent slot, read from one table that a test holds complete."""

import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cache
from pathlib import Path

from teatree.config import OverlayEntry
from teatree.config.discovery import overlay_entry_points
from teatree.core.gates.run_step_gate import StepName
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.session_guard.command_inventory import CLI_ROWS

ROUTES_FILE = Path(__file__).with_name("t3_routes.toml")
OVERLAY_PLACEHOLDER = "<overlay>"
SEPARATOR = "--"
ADMIN_ASKER = "admin"
REVIEW_RUN_WRITES_NOTHING = (
    "a reviewing run returns its findings in its final JSON; the server posts them and records what it did"
)
#: Every write the session guard gates (a post, a push, an approval, a merge), and the reviewer policy.
_GATED_WRITES: frozenset[str] = frozenset(
    {*(path for path, row in CLI_ROWS.items() if row.action is not None), "review apply-reviewer-policy"}
)


class Via(StrEnum):
    LOCAL = "local"
    BRIDGED = "bridged"
    MCP = "mcp"
    REFUSED = "refused"


class Bound(StrEnum):
    TASK = "task"
    TICKET = "ticket"
    MESSAGE = "message"


@dataclass(frozen=True, slots=True)
class Route:
    via: Via
    listed: bool = True
    hint: str = ""
    bound: Bound | None = None
    depth: int = 0
    phase: str = ""
    serves: str = ""
    asker: str = ""
    refused_phases: frozenset[str] = frozenset()
    #: How the command names the step of the ticket it records, right after the ticket; a run names only its own.
    step_name: StepName | None = None
    #: The phases whose runs may name a ticket that is not their own on this bound route.
    any_ticket_for: frozenset[str] = frozenset()


UNLISTED = Route(Via.LOCAL, listed=False)


@cache
def listed_overlays() -> frozenset[str]:
    registered = {OverlayEntry.canonical_overlay_name(ep.name) for ep in overlay_entry_points()}
    return frozenset({*registered, OVERLAY_PLACEHOLDER})


def load_table(path: Path) -> dict[str, Route]:
    table: dict[str, Route] = {}
    for block in tomllib.loads(path.read_text(encoding="utf-8"))["route"]:
        via, hint = Via(block["via"]), block.get("hint", "")
        bound = Bound(block["bound"]) if "bound" in block else None
        phase, serves = str(block.get("phase", "")), str(block.get("serves", ""))
        if (asker := str(block.get("asker", ""))) not in {"", ADMIN_ASKER}:
            msg = f"{asker!r} is not an asker a route is kept for in {path.name}"
            raise ValueError(msg)
        for command in block["commands"]:
            if command in table:
                msg = f"{command!r} is listed twice in {path.name}"
                raise ValueError(msg)
            table[command] = Route(
                via,
                hint=hint,
                bound=bound,
                depth=len(command.split()),
                phase=phase,
                serves=serves,
                asker=asker,
                step_name=StepName(block["step_name"]) if "step_name" in block else None,
                any_ticket_for=frozenset(block.get("any_ticket_for", ())),
            )
    return table


@cache
def _table() -> dict[str, Route]:
    return load_table(ROUTES_FILE)


def without_overlay(argv: Sequence[str]) -> list[str]:
    words = list(argv)
    return words[1:] if words and words[0] in listed_overlays() else words


def _without_separators(argv: Sequence[str]) -> list[str]:
    # Each Click group consumes a `--` before its subcommand: `review -- record` runs `review record`.
    return [word for word in argv if word != SEPARATOR]


def command_words(argv: Sequence[str]) -> list[str]:
    return without_overlay(_without_separators(argv))


@cache
def writes_refused_to_a_review_run() -> frozenset[str]:
    """Every gated write, and the command a slot is served in its place: ``t3 push`` runs the ticket's publish."""
    served = (
        " ".join(command_words(route.serves.split()))
        for command, route in _table().items()
        if route.serves and command in _GATED_WRITES
    )
    return _GATED_WRITES | frozenset(served)


def classify(argv: Sequence[str]) -> Route:
    words = command_words(argv)
    prefixes = [" ".join(words[:end]) for end in range(len(words), 0, -1)]
    route = next((found for prefix in prefixes if (found := _table().get(prefix)) is not None), UNLISTED)
    if writes_refused_to_a_review_run().isdisjoint(prefixes):
        return route
    return replace(route, refused_phases=VERDICT_REVIEW_PHASES)


def arguments_after(argv: Sequence[str], route: Route) -> list[str]:
    """The raw words after the overlay and the route's command words, whatever separators sat among them."""
    words = _without_separators(argv)
    commands = route.depth + (len(words) - len(without_overlay(words)))
    for index, word in enumerate(argv):
        if commands == 0:
            return list(argv[index:])
        if word != SEPARATOR:
            commands -= 1
    return []
