"""A poller only replays: it reads the forge, maps the change to its webhook payload, builds the record, calls ``ingest``.

Every scanner carries one trigger kind (``teatree/source_activity/pollers.py``). A REPLAY scanner's module is held
to the import allow-list, builds no ``ScanSignal``, writes nothing and returns ``[]`` from ``scan``. A scanner a clock and
state no delivery reports start is a TIMER and says why; one that reads no forge is NOT_FORGE. The only scanners that
still decide on a delivery are the two drains, listed here so the list only shrinks.
"""

import ast
import sys
from importlib import import_module
from pathlib import Path

from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions import issues, lifecycle, merge, own_mr, review_request, reviewer, router
from teatree.source_activity.pollers import SCANNER_TRIGGERS, TIMER_REASONS, Trigger

REACTION_FAMILIES = {
    module.__name__.rpartition(".")[2]: module
    for module in (own_mr, merge, reviewer, review_request, lifecycle, issues)
}
_DECIDING = frozenset({Trigger.CONTENT, Trigger.STATE})
_DRAIN = "drain"

STILL_DECIDING: dict[str, frozenset[str]] = {
    _DRAIN: frozenset(
        {
            "teatree.loop.scanners.incoming_events.IncomingEventsScanner",
            "teatree.loop.scanners.gitlab_events.GitLabEventsScanner",
        }
    ),
}

#: Module prefix -> the names a REPLAY module may import from it; None admits every name.
ALLOWED_IMPORTS: dict[str, frozenset[str] | None] = {
    "teatree.backends.gitlab": None,
    "teatree.backends.github": None,
    "teatree.backends.pubsub": None,
    "teatree.core.backend_protocols": None,
    "teatree.types": None,
    "teatree.core.views._gitlab_poll_payload": None,
    "teatree.core.views._github_poll_payload": None,
    "teatree.core.views._gitlab_record": frozenset({"gitlab_ingestion_record"}),
    "teatree.core.views._github_record": frozenset({"github_ingestion_record", "object_id"}),
    "teatree.loop.scanners.replay_driver": frozenset(
        {"FIRST_LOOKBACK", "FIRST_REACH", "OVERLAP", "PAGE", "Replayed", "replay_each"}
    ),
    "teatree.core.intake.supersession": frozenset({"forge_version"}),
    "teatree.core.overlay": frozenset({"OverlayBase"}),
    "teatree.core.overlay_url": frozenset({"get_overlay_for_url"}),
    "teatree.utils.forge": frozenset({"FORGE_HOSTS"}),
    "teatree.utils.throttled_log": frozenset({"warn_throttled"}),
    "teatree.core.intake.forge_ingest_counting": frozenset({"count_ingest"}),
    "teatree.core.views._webhook_persistence": frozenset({"ingest", "IngestOutcome"}),
    "teatree.core.models.incoming_event": frozenset({"IncomingEvent"}),
    "teatree.core.models.replay_cursor": frozenset({"ReplayCursor"}),
    "teatree.loop.scanners.base": frozenset({"ScanSignal", "ScannerError", "ScannerErrorClass"}),
    "django.utils.timezone": None,
    "django.utils": frozenset({"timezone"}),
}
_WRITES = frozenset(
    {
        "save",
        "create",
        "bulk_create",
        "bulk_update",
        "update",
        "update_or_create",
        "get_or_create",
        "delete",
        "post",
        "post_message",
        "send",
    }
)


def _admitted(module: str, name: str | None) -> bool:
    if module.partition(".")[0] in sys.stdlib_module_names:
        return True
    for prefix, names in ALLOWED_IMPORTS.items():
        if module == prefix or module.startswith(f"{prefix}."):
            return names is None or name in names
    return False


def _imports(tree: ast.Module) -> list[tuple[str, str | None]]:
    found: list[tuple[str, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, None) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.extend((node.module or "", alias.name) for alias in node.names)
    return found


def _scan_returns(tree: ast.Module, scanner: str) -> list[ast.Return]:
    return [
        node
        for cls in ast.walk(tree)
        if isinstance(cls, ast.ClassDef) and cls.name == scanner
        for method in cls.body
        if isinstance(method, ast.FunctionDef) and method.name == "scan"
        for node in ast.walk(method)
        if isinstance(node, ast.Return)
    ]


def decisions_in(source: str, scanner: str) -> list[str]:
    """Each way the module of a REPLAY *scanner* still decides; empty when it only replays."""
    tree = ast.parse(source)
    found = [
        f"imports {name or module} from {module}" for module, name in _imports(tree) if not _admitted(module, name)
    ]
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        callee = ast.unparse(call.func)
        if callee.rpartition(".")[2] == "ScanSignal":
            found.append(f"builds a signal: {callee}")
        elif isinstance(call.func, ast.Attribute) and call.func.attr in _WRITES:
            found.append(f"writes: {callee}")
    returns = _scan_returns(tree, scanner)
    if not returns:
        found.append(f"{scanner}.scan never returns")
    found.extend(
        f"{scanner}.scan returns {ast.unparse(node.value) if node.value else 'None'}"
        for node in returns
        if not (isinstance(node.value, ast.List) and not node.value.elts)
    )
    return found


def _source_of(scanner: str) -> tuple[str, str]:
    module, _, qualname = scanner.rpartition(".")
    path = import_module(module).__file__
    assert path is not None, module
    return Path(path).read_text(encoding="utf-8"), qualname


def test_a_replay_scanner_only_reads_maps_builds_and_ingests() -> None:
    replaying = [name for name, kind in SCANNER_TRIGGERS.items() if kind is Trigger.REPLAY]

    assert {name: decisions for name in replaying if (decisions := decisions_in(*_source_of(name)))} == {}


def test_the_replay_driver_every_replay_scanner_shares_decides_nothing_either() -> None:
    source, _ = _source_of("teatree.loop.scanners.replay_driver.replay_each")
    no_scanner_class = "replay_each.scan never returns"

    assert [decision for decision in decisions_in(source, "replay_each") if decision != no_scanner_class] == []


def test_no_scanner_decides_on_a_delivery_but_the_two_drains() -> None:
    deciding = {name for name, kind in SCANNER_TRIGGERS.items() if kind in _DECIDING}
    listed = frozenset().union(*STILL_DECIDING.values())

    assert deciding - listed == set(), "a new deciding scanner: make it REPLAY, or a TIMER that says why"
    assert listed - deciding == set(), "reclassified: take it off STILL_DECIDING"


def test_only_the_drain_family_is_listed() -> None:
    assert STILL_DECIDING.keys() == {_DRAIN}


def test_every_timer_scanner_says_why_a_clock_and_no_forge_change_starts_it() -> None:
    timers = {name for name, kind in SCANNER_TRIGGERS.items() if kind is Trigger.TIMER}

    assert timers == TIMER_REASONS.keys()
    assert [name for name, reason in TIMER_REASONS.items() if len(reason.split()) < 8] == []


def test_each_family_exposes_its_reactions_and_the_router_reads_them_all_once() -> None:
    for module in REACTION_FAMILIES.values():
        assert isinstance(module.REACTIONS, tuple)
        assert all(isinstance(reaction, EventHandler) for reaction in module.REACTIONS)
    ordered = [reaction for module in REACTION_FAMILIES.values() for reaction in module.REACTIONS]
    names = [(reaction.source, reaction.name) for reaction in router.REACTIONS]

    assert list(router.FORGE_REACTIONS) == ordered
    assert {reaction.handle for reaction in router.REACTIONS} == {reaction.handle for reaction in ordered}
    assert len(names) == len(set(names))


_REPLAY = """
from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.models.incoming_event import IncomingEvent
from teatree.core.views._gitlab_poll_payload import note_payload
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import ingest


class Poller:
    def scan(self):
        for note in GitLabAPI().list_notes():
            ingest(gitlab_ingestion_record(note_payload({}, note, merge_request={"iid": 1}), delivery_id="",
                                           event_header="", origin=IncomingEvent.Origin.POLL, occurred_at=None))
        return []
"""

_DECIDING_SOURCE = """
from teatree.core.models import PullRequest
from teatree.loop.scanners.base import ScanSignal


class Poller:
    def scan(self):
        PullRequest.objects.filter(pk=1).update(state="merged")
        return [ScanSignal(kind="my_pr.merge", summary="")]
"""


def test_the_pin_passes_a_poller_that_only_replays() -> None:
    assert decisions_in(_REPLAY, "Poller") == []


def test_the_pin_names_every_way_a_poller_decides() -> None:
    assert decisions_in(_DECIDING_SOURCE, "Poller") == [
        "imports PullRequest from teatree.core.models",
        "writes: PullRequest.objects.filter(pk=1).update",
        "builds a signal: ScanSignal",
        "Poller.scan returns [ScanSignal(kind='my_pr.merge', summary='')]",
    ]
