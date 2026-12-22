"""The factory's one coordinator is named in one place, and every reader of the idle policy says whether it is it."""

import ast
from pathlib import Path

import pytest

from teatree.agent_sandbox import dispatch, placement
from teatree.agents import coordinator_audience
from teatree.core import coordinator_turn, managers_admission
from teatree.core.managers_admission import ADMIN_COORDINATING_SEATS, COORDINATING_SEATS, NON_ADMIN_COORDINATING_SEATS
from teatree.core.models import task_attempt_start
from teatree.loop.slack_answer import card_discussion, coordinator_keeper, coordinator_route, orchestration
from teatree.loop.slack_answer.orchestration import _RESTART_TS_PREFIX
from tests.conformance._src_tree import resolved_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
_HOMES = {
    "is_resident_coordinator": Path(coordinator_turn.__file__).resolve(),
    "resident_coordinators": Path(coordinator_turn.__file__).resolve(),
    "every_resident_coordinator": Path(coordinator_turn.__file__).resolve(),
    "start_resident_coordinator": Path(coordinator_route.__file__).resolve(),
    "quick_ends": Path(coordinator_keeper.__file__).resolve(),
    "FIRST_RESTART_WAIT": Path(coordinator_keeper.__file__).resolve(),
    "QUICK_RESTARTS_SIGNALLED": Path(coordinator_keeper.__file__).resolve(),
    "is_keeper_start": Path(orchestration.__file__).resolve(),
    "started_by_the_keeper": Path(orchestration.__file__).resolve(),
    "work_started_at": Path(task_attempt_start.__file__).resolve(),
    "resident_coordinator_active": Path(coordinator_turn.__file__).resolve(),
    "ADMIN_COORDINATING_SEATS": Path(managers_admission.__file__).resolve(),
    "pool_of": Path(dispatch.__file__).resolve(),
    "COORDINATOR_RUN_NUMBER": Path(placement.__file__).resolve(),
    "audience_lines": Path(coordinator_audience.__file__).resolve(),
    "AUDIENCE_RULE": Path(coordinator_audience.__file__).resolve(),
}


def _defined(node: ast.AST) -> str | None:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return node.name
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return node.id
    return None


def _second_definitions(root: Path) -> list[str]:
    return [
        f"{path}:{getattr(node, 'lineno', 0)}: {name}"
        for path, tree in resolved_modules(root)
        for node in walk_nodes(tree)
        if (name := _defined(node)) in _HOMES and path != _HOMES[name]
    ]


def _policy_reads_without_the_resident_answer(root: Path) -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for path, tree in resolved_modules(root)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", "")) == "idle_policy_for"
        and not any(keyword.arg == "resident" for keyword in node.keywords)
    ]


def _callers(root: Path, name: str) -> set[Path]:
    return {
        path
        for path, tree in resolved_modules(root)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == name
    }


def _keeper_prefix_spellings(root: Path) -> int:
    nodes = [node for _path, tree in resolved_modules(root) for node in walk_nodes(tree)]
    reads = [node for node in nodes if isinstance(node, ast.Name) and node.id == "_RESTART_TS_PREFIX"]
    literals = [
        node
        for node in nodes
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _RESTART_TS_PREFIX in node.value
    ]
    return len([node for node in reads if isinstance(node.ctx, ast.Load)]) + len(literals)


def _run_start_copies(root: Path) -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for path, tree in resolved_modules(root)
        for node in walk_nodes(tree)
        if isinstance(node, ast.BoolOp)
        and isinstance(node.op, ast.Or)
        and [getattr(value, "attr", "") for value in node.values] == ["admitted_at", "claimed_at"]
        and path != _HOMES["work_started_at"]
    ]


def _selects_the_attended_peer(root: Path) -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for path, tree in resolved_modules(root)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Compare)
        and any(isinstance(op, ast.Eq) for op in node.ops)
        and any(getattr(side, "attr", getattr(side, "id", "")) == "OPERATOR_HARNESS" for side in node.comparators)
    ]


def test_no_reply_router_picks_the_attended_peer_as_its_recipient(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        'peers = [p for p in peers if p["harness"] == live_mailbox.OPERATOR_HARNESS]\n', encoding="utf-8"
    )

    assert _selects_the_attended_peer(SRC / "teatree" / "loop") == []
    assert _selects_the_attended_peer(tmp_path) == [f"{(tmp_path / 'planted.py').resolve()}:1"]


def test_what_a_keeper_start_is_is_spelled_once_and_read_in_one_predicate() -> None:
    assert _keeper_prefix_spellings(SRC) == 3, "the literal, its read where a restart is minted, and is_keeper_start"
    assert _callers(SRC, "is_keeper_start") == {Path(orchestration.__file__).resolve()}


def test_when_a_run_started_working_is_answered_only_by_the_task(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        'since = task.admitted_at or task.claimed_at\nkept = ts.startswith("coordinator-keeper-")\n', encoding="utf-8"
    )

    assert _run_start_copies(SRC) == []
    assert (len(_run_start_copies(tmp_path)), _keeper_prefix_spellings(tmp_path)) == (1, 1)


def test_the_keeper_is_the_only_respawn_and_starts_through_the_one_resident_start() -> None:
    keeper, route = Path(coordinator_keeper.__file__).resolve(), Path(coordinator_route.__file__).resolve()

    assert _callers(SRC, "coordinator_restart") == {keeper}
    assert _callers(SRC, "start_resident_coordinator") == {keeper, route}
    assert _callers(SRC, "resident_coordinator_active") <= {route}


def _coordinating_mints(root: Path) -> set[Path]:
    """Modules that create a coordinating row: a ``phase=`` naming the coordinating phase on a dispatch or create."""
    return {
        path
        for path, tree in resolved_modules(root)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", "")) in {"dispatch_work", "create"}
        and any(
            keyword.arg == "phase"
            and (
                getattr(keyword.value, "id", "") == "COORDINATING_PHASE"
                or getattr(keyword.value, "value", "") == "coordinating"
            )
            for keyword in node.keywords
        )
    }


def test_every_coordinator_start_hands_over_to_the_live_coordinator_through_the_one_route() -> None:
    route = Path(coordinator_route.__file__).resolve()

    assert _callers(SRC, "start_coordinator_task") == {route}
    assert _callers(SRC, "hand_to_the_live_coordinator") == {route, Path(card_discussion.__file__).resolve()}
    assert _coordinating_mints(SRC) == {route}


def test_the_mint_scan_sees_a_second_coordinator_start(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        'start_coordinator_task(origin, said=text)\nTask.objects.create(ticket=t, phase="coordinating")\n',
        encoding="utf-8",
    )
    planted = (tmp_path / "planted.py").resolve()

    assert (_callers(tmp_path, "start_coordinator_task"), _coordinating_mints(tmp_path)) == ({planted}, {planted})


def test_the_resident_coordinator_is_defined_only_in_its_home() -> None:
    assert _second_definitions(SRC) == []


def test_every_reader_of_the_idle_policy_says_whether_the_session_is_the_resident_one() -> None:
    assert _policy_reads_without_the_resident_answer(SRC) == []


def test_the_admins_share_one_coordinating_seat_beside_the_colleagues() -> None:
    assert ADMIN_COORDINATING_SEATS == 1
    assert COORDINATING_SEATS == ADMIN_COORDINATING_SEATS + NON_ADMIN_COORDINATING_SEATS


@pytest.mark.parametrize(
    "source",
    [
        "def resident_coordinators(overlay): ...",
        "ADMIN_COORDINATING_SEATS = 2",
        "policy = idle_policy_for(phase)",
        "def work_started_at(task): ...",
        "FIRST_RESTART_WAIT = 1",
        "QUICK_RESTARTS_SIGNALLED = 2",
        "def started_by_the_keeper(task): ...",
    ],
)
def test_the_scans_see_a_second_definition_or_a_blind_reader(tmp_path: Path, source: str) -> None:
    (tmp_path / "planted.py").write_text(source + "\n", encoding="utf-8")

    assert len(_second_definitions(tmp_path)) + len(_policy_reads_without_the_resident_answer(tmp_path)) == 1
