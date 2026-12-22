"""A slot is promised in one place, and admission bounds follow the seat count."""

import ast
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import pytest

from teatree.core.admission.measured_admission import seat_bound
from tests._factory_owned import instance_sources
from tests.conformance._src_tree import parsed_file

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
SANDBOX = SRC / "agent_sandbox"
NO_SLOT_MESSAGE = "no idle sandbox slot"
SETTING_HOMES = {
    "FACTORY_AGENT_LEASE": "agent_sandbox/placement.py",
    "FACTORY_AGENT_INSTANCE": "agent_sandbox/placement.py",
    "FACTORY_AGENT_RUN_SOCKETS_DIR": "agent_sandbox/demand.py",
    "FACTORY_LARGE_RUN_PHASES": "agent_sandbox/demand.py",
    "FACTORY_AGENT_RUNNER_DIR": "agent_sandbox/runner.py",
    "FACTORY_AGENT_RUN_WAIT_SECONDS": "agent_sandbox/client.py",
}
SLOT_COUNT = 15
SEAT_BOUNDS = {SLOT_COUNT: 64, None: 1, 0: 0}


def _modules() -> tuple[tuple[Path, ast.Module], ...]:
    """Every source module, parsed once per process through the shared cache: the scans below only walk the trees."""
    return tuple((path, parsed_file(path)) for path in SRC.rglob("*.py"))


@dataclass(frozen=True, slots=True)
class Reach:
    module: str
    names: frozenset[str]
    homes: frozenset[str]


SANDBOX_MODULE = "teatree.agent_sandbox"
REACHES = {
    "a placement built outside the run's two entries": Reach(
        f"{SANDBOX_MODULE}.job_placement", frozenset({"JobPlacement"}), frozenset({"client.py", "dispatch.py"})
    ),
    "a run handed to a runner socket outside a placement": Reach(
        f"{SANDBOX_MODULE}.placement",
        frozenset({"greeted", "hand_over", "exit_status_of", "request_of"}),
        frozenset({"client.py", "job_placement.py"}),
    ),
    "a runner socket found outside a placement": Reach(
        f"{SANDBOX_MODULE}.runner", frozenset({"SOCKET_NAME"}), frozenset({"client.py", "job_placement.py"})
    ),
    "a run lease named outside the lease holder": Reach(
        f"{SANDBOX_MODULE}.placement", frozenset({"LEASE_PREFIX"}), frozenset({"dispatch.py", "job_placement.py"})
    ),
    "a signature made or checked outside the handshakes": Reach(
        f"{SANDBOX_MODULE}.trust",
        frozenset({"sign", "verify"}),
        frozenset({"lease_renewal.py", "placement.py", "runner.py"}),
    ),
}
LITERAL_HOMES = {
    "runner.sock": "agent_sandbox/runner.py",
    "agent-run-": "agent_sandbox/run_directories.py",
    "run-lease:": "core/modelkit/loop_runs.py",
}
VIOLATIONS = {
    "a placement built outside the run's two entries": (
        "import teatree.agent_sandbox.job_placement\nteatree.agent_sandbox.job_placement.JobPlacement"
    ),
    "a run handed to a runner socket outside a placement": "from teatree.agent_sandbox import placement\n"
    "placement.hand_over",
    "a runner socket found outside a placement": "from teatree.agent_sandbox.runner import SOCKET_NAME",
    "a run lease named outside the lease holder": "from teatree.agent_sandbox.placement import LEASE_PREFIX",
    "a signature made or checked outside the handshakes": "from teatree.agent_sandbox import trust\ntrust.verify",
}


def _dotted(node: ast.expr) -> str:
    match node:
        case ast.Name(id=name):
            return name
        case ast.Attribute(value=value, attr=attr):
            return f"{_dotted(value)}.{attr}"
        case _:
            return ""


def _reached(tree: ast.Module, reach: Reach) -> list[int]:
    short = reach.module.rsplit(".", 1)[-1]
    return [
        node.lineno
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == reach.module
            and any(alias.name in reach.names for alias in node.names)
        )
        or (
            isinstance(node, ast.Attribute)
            and node.attr in reach.names
            and _dotted(node.value).rsplit(".", 1)[-1] == short
        )
    ]


def _strays(modules: list[tuple[str, ast.Module]], reach: Reach) -> list[str]:
    homes = {f"agent_sandbox/{home}" for home in reach.homes}
    return sorted(f"{path}:{line}" for path, tree in modules if path not in homes for line in _reached(tree, reach))


def _tree() -> list[tuple[str, ast.Module]]:
    return [(path.relative_to(SRC).as_posix(), tree) for path, tree in _modules()]


@pytest.mark.parametrize("what", sorted(REACHES))
def test_a_slot_is_reached_only_through_the_placement(what: str) -> None:
    assert _strays(_tree(), REACHES[what]) == [], what


@pytest.mark.parametrize("what", sorted(REACHES))
def test_a_direct_reach_planted_elsewhere_is_caught(what: str) -> None:
    planted = [("ops/elsewhere.py", ast.parse(VIOLATIONS[what]))]

    assert _strays(planted, REACHES[what]), what


def _names_it(text: str, literal: str) -> bool:
    # Inside a longer dashed word (a directory such as factory-agent-run-sockets) the literal is another name.
    return re.search(rf"(?<![\w-]){re.escape(literal)}", text) is not None


def test_the_runner_socket_and_the_seat_lease_are_spelled_in_one_place() -> None:
    spelled = {
        literal: sorted(
            path
            for path, tree in _tree()
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and _names_it(node.value, literal)
        )
        for literal in LITERAL_HOMES
    }

    assert spelled == {literal: [home] for literal, home in LITERAL_HOMES.items()}


@pytest.mark.parametrize(
    ("text", "names_a_run"),
    [
        ("agent-run-", True),
        ("/data/run-sockets/agent-run-0a1b2c3d", True),
        ("--name=agent-run-1", True),
        ('name: "agent-run-{run}"', True),
        ("'agent-run-'", True),
        ("/run/factory-agent-run-sockets", False),
    ],
)
def test_a_run_name_is_seen_wherever_it_is_spelled_but_inside_a_longer_dashed_word(
    text: str, *, names_a_run: bool
) -> None:
    assert _names_it(text, "agent-run-") is names_a_run


def test_the_message_for_a_missing_slot_is_built_in_one_place() -> None:
    builders = sorted(
        f"{path.relative_to(SRC).as_posix()}:{node.lineno}"
        for path, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and NO_SLOT_MESSAGE in node.value
    )

    assert len(builders) == 1, builders
    assert builders[0].startswith("core/modelkit/task_failure_taxonomy.py:")


def test_admission_bounds_follow_the_seat_count() -> None:
    assert {slots: seat_bound(slots) for slots in SEAT_BOUNDS} == SEAT_BOUNDS


def test_where_a_run_goes_and_the_seat_it_carries_are_each_named_in_one_place() -> None:
    named = {
        setting: sorted(
            path.relative_to(SRC).as_posix()
            for path, tree in _modules()
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and node.value == setting
        )
        for setting in SETTING_HOMES
    }

    assert named == {setting: [home] for setting, home in SETTING_HOMES.items()}


WATCHED = frozenset(
    {
        "WORKER_SEATS",
        "WORKER_SEATS_FROM",
        "free_places",
        "SeatWaitError",
        "SEAT_WAIT_REASON",
        "waited_for_a_seat",
        "only_waited_for_a_seat",
        "WAITS",
        "refused_by_the_checks",
    }
)


class _Reads(ast.NodeVisitor):
    """Where each watched name is read: ``path:function`` inside a function, ``path:`` outside one."""

    def __init__(self, path: str, found: dict[str, list[str]]) -> None:
        self.path, self.found, self.function = path, found, ""

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        outer, self.function = self.function, node.name
        self.generic_visit(node)
        self.function = outer

    def _note(self, name: str) -> None:
        if name in WATCHED:
            self.found.setdefault(name, []).append(f"{self.path}:{self.function}")

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._note(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._note(node.attr)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            self._note(alias.name)


@cache
def _reads() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in {*instance_sources(), SRC / "core/managers_admission.py"}:
        _Reads(path.relative_to(SRC).as_posix(), found).visit(parsed_file(path))
    return found


def _loads(name: str) -> list[str]:
    assert name in WATCHED
    return sorted(_reads().get(name, []))


def test_the_seats_kept_for_the_worker_are_counted_in_one_place() -> None:
    home = ["core/managers_admission.py:task_count"]

    assert _loads("WORKER_SEATS") == home
    assert _loads("WORKER_SEATS_FROM") == home
    assert _loads("free_places") == [
        "agent_sandbox/dispatch.py:has_room",
        "agent_sandbox/dispatch.py:promise",
    ]


def test_a_seat_wait_is_raised_in_one_place_and_read_in_one_place() -> None:
    sandbox, tickets = "agent_sandbox", "started_tickets"

    assert _loads("SeatWaitError") == [
        f"{sandbox}/dispatch.py:",
        f"{sandbox}/dispatch.py:held",
        f"{sandbox}/slot_hooks.py:",
        f"{sandbox}/slot_hooks.py:ran",
    ]
    assert _loads("SEAT_WAIT_REASON") == [f"{sandbox}/slot_hooks.py:waited_for_a_seat"]
    assert _loads("waited_for_a_seat") == [f"{tickets}/push_job.py:", f"{tickets}/push_job.py:_settled"]
    assert _loads("only_waited_for_a_seat") == [f"{tickets}/recovery.py:_recover"]


def test_a_push_the_checks_refused_is_told_apart_in_one_place_and_read_in_one_place() -> None:
    tickets = "started_tickets"

    assert _loads("WAITS") == [f"{tickets}/push_job.py:_settled"]
    assert _loads("refused_by_the_checks") == [f"{tickets}/recovery.py:_refused_by_the_checks"]
