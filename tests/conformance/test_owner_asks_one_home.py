"""Each ledger concept has one home: a second spelling of it elsewhere in the ledger's modules fails here."""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests._factory_owned import SRC_ROOT, instance_sources
from tests.conformance._src_tree import python_files

SRC = SRC_ROOT
LEDGER = (
    *sorted((SRC / "owner_asks").glob("*.py")),
    SRC / "owner_asks" / "owner_ask_pointer.py",
    SRC / "owner_asks" / "owner_ask_settings.py",
    *sorted((SRC / "ops" / "models").glob("owner_ask*.py")),
    SRC / "owner_asks" / "coordinator_watch.py",
    SRC / "seam_default" / "followup_jobs.py",
    SRC / "ops" / "management" / "commands" / "asks.py",
)


def _modules_imported(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def _calls(path: Path) -> Iterator[ast.Call]:
    return (node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(node, ast.Call))


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else ""


def _where(spelling: str, *, among: tuple[Path, ...] = LEDGER) -> set[str]:
    return {path.name for path in among for call in _calls(path) if _dotted(call.func) == spelling}


def test_only_the_settings_module_reads_the_overlays_row_for_the_ledger() -> None:
    readers = {path.name for path in LEDGER if "teatree.seam_default.registry" in _modules_imported(path)}

    assert readers == {"owner_ask_settings.py"}


def test_the_ledger_tick_is_started_by_the_command_and_the_driver_alone() -> None:
    importers = {
        path.relative_to(SRC).as_posix()
        for path in instance_sources()
        if "teatree.owner_asks.dispatch" in _modules_imported(path)
    }

    assert importers == {"ops/management/commands/asks.py", "owner_asks/scanner.py"}


def test_one_module_makes_the_ledgers_worker_tasks_and_one_function_their_synthetic_tickets() -> None:
    dispatch = SRC / "ops" / "models" / "owner_ask_dispatch.py"
    maker = next(
        node
        for node in ast.walk(ast.parse(dispatch.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef) and node.name == "synthetic_ticket"
    )
    spelled_in_the_maker = [
        inner
        for inner in ast.walk(maker)
        if isinstance(inner, ast.Call) and _dotted(inner.func) == "Ticket.creation_overlay"
    ]

    assert _where("Task.objects.create") == {"owner_ask_dispatch.py"}
    assert _where("Ticket.creation_overlay") == {"owner_ask_dispatch.py"}
    assert len(spelled_in_the_maker) == 1


def test_the_snapshot_of_the_current_ledger_is_built_and_published_in_one_function() -> None:
    def publishes_a_fresh_build(call: ast.Call) -> bool:
        built = (inner for arg in call.args for inner in ast.walk(arg) if isinstance(inner, ast.Call))
        return _dotted(call.func) in {"snapshot.publish", "publish"} and any(_dotted(c.func) == "build" for c in built)

    spellings = {path.name for path in instance_sources() for call in _calls(path) if publishes_a_fresh_build(call)}

    assert spellings == {"snapshot.py"}


def test_what_counts_as_a_task_being_worked_and_the_task_tree_walk_are_each_spelled_once() -> None:
    def attributes(path: Path) -> list[str]:
        return [
            _dotted(node)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Attribute)
        ]

    def keywords(path: Path) -> list[str]:
        return [kw.arg or "" for call in _calls(path) for kw in call.keywords]

    assert [p.name for p in LEDGER for a in attributes(p) if a == "Task.Status.CLAIMED"] == ["owner_ask_filters.py"]
    assert [p.name for p in LEDGER for k in keywords(p) if k == "parent_task_id__in"] == ["owner_ask_dispatch.py"]


def test_the_watch_reads_quota_and_load_through_the_cores_pressure_reader_and_no_other_module_does() -> None:
    assert _where("pressure_for", among=tuple(instance_sources())) == {"coordinator_watch.py"}
    assert _where("os.getloadavg", among=(SRC / "owner_asks" / "coordinator_watch.py",)) == set()


def test_whether_the_owner_put_an_ask_on_hold_is_decided_in_the_report_alone() -> None:
    readers = {
        path.name
        for path in (*LEDGER, *sorted((SRC.parents[1] / "scripts" / "hooks").glob("owner_ask_*.py")))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == "waiting_until"
    }
    assert readers == {"report.py"}


def _nodes(path: Path) -> Iterator[ast.AST]:
    return ast.walk(ast.parse(path.read_text(encoding="utf-8")))


def test_the_forward_walk_is_spelled_in_the_vocabulary_and_only_delivery_walks_an_ask_to_delivered() -> None:
    readers = {
        path.name for path in LEDGER for node in _nodes(path) if isinstance(node, ast.Name) and node.id == "FORWARD"
    }
    to_delivered = {
        path.name
        for path in LEDGER
        for call in _calls(path)
        if _dotted(call.func) == "forward_steps" and ast.unparse(call.args[-1]) == "AskState.DELIVERED"
    }

    assert readers == {"owner_ask_vocabulary.py"}
    assert to_delivered == {"delivery.py"}


def test_whether_a_restate_holds_is_decided_in_one_module_and_asked_only_by_the_tick() -> None:
    sources = tuple(instance_sources())
    readers = {
        path.name
        for path in sources
        for node in _nodes(path)
        if isinstance(node, ast.Attribute) and _dotted(node) == "DispatchOutcome.UNCHANGED"
    }

    assert readers == {"owner_ask_dispatch.py", "restated_facts.py"}
    assert _where("restated_facts.hold", among=sources) == {"dispatch.py"}
    assert _where("restated_facts.receive", among=sources) == {"dispatch.py"}


def test_a_list_of_references_is_read_back_in_verify_alone() -> None:
    assert _where("read_back") == {"verify.py", "asks.py", "flush.py"}
    assert _where("read_each") == {"importer.py", "restated_facts.py"}


def test_the_sites_that_open_a_new_worker_slot_are_the_known_five() -> None:
    def bumps(function: ast.AST) -> bool:
        return any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "update"
            and any(keyword.arg == "generation" for keyword in call.keywords)
            for call in ast.walk(function)
        )

    sites = sorted(
        (path.name, node.name)
        for path in LEDGER
        for node in _nodes(path)
        if isinstance(node, ast.FunctionDef) and bumps(node)
    )

    assert sites == [
        ("owner_ask.py", "release_agent"),
        ("owner_ask.py", "requeue_as_stale"),
        ("owner_ask.py", "requeue_as_stalled"),
        ("owner_ask_confirmation.py", "_new_worker_slot"),
        ("owner_ask_dispatch.py", "settle"),
    ]


def test_every_read_the_loop_makes_on_a_runs_word_is_bounded_to_the_workspace() -> None:
    restated = SRC / "owner_asks" / "restated_facts.py"
    reads = [call for call in _calls(restated) if _dotted(call.func) == "read_each"]

    assert reads
    assert all(any(keyword.arg == "workspace" for keyword in call.keywords) for call in reads)


def test_the_restated_facts_key_is_spelled_once() -> None:
    spellings = {
        path.relative_to(SRC).as_posix()
        for path in python_files(SRC)
        for node in _nodes(path)
        if isinstance(node, ast.Constant) and node.value == "restated_facts"
    }

    assert spellings == {"agents/result_schema_restating.py"}


def test_what_a_restate_may_deliver_an_ask_on_is_decided_in_the_confirmation_home() -> None:
    sources = tuple(instance_sources())
    deciders = {"evidence_refusal", "restate_delivers_on", "owns_merge_request"}
    defined = {
        path.name
        for path in sources
        for node in _nodes(path)
        if isinstance(node, ast.FunctionDef) and node.name in deciders
    }
    restate_actor = {
        path.name
        for path in sources
        for node in _nodes(path)
        if isinstance(node, ast.Attribute) and _dotted(node) == "Actor.RESTATE"
    }

    assert defined == {"owner_ask_confirmation.py"}
    assert restate_actor == {"restated_facts.py"}
