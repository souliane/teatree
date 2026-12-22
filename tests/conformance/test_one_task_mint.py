"""Task rows are created, and the in-flight lock is read, in one home; each list below may only shrink."""

import ast
from collections.abc import Callable

from tests.conformance._src_tree import SRC_DIR, src_modules

_MINT = "core/factory/phase_task_mint.py"

_CREATORS: dict[str, str] = {
    _MINT: "the one mint",
    "core/models/directive_dispatch.py": "one task per directive row: the directive is the input, it never repeats",
    "loop/slack_answer/orchestration.py": "one task per Slack message on the standing conversation row",
    "loop/scanners/phase_cadence.py": "cadence task, deduped by its scanner's own clock",
    "core/models/task_handoff.py": (
        "children of one finished task: a resume is created behind a claimed discussion child on purpose, "
        "and each carries a session continuation the mint does not set"
    ),
    "core/models/task.py": "spawn_child_tasks opens one task per repo in the same phase; the mint would collapse them",
    "core/models/auto_review_dispatch.py": (
        "a re-armed review is created while the armed one is open, then replaces it; the mint returns the open one"
    ),
    "core/models/critic_dispatch.py": (
        "one critic task per (transition, head) dispatch row; two transitions of one ticket may be judged at once"
    ),
    "core/task_parts/split.py": (
        "one coding task per part of a split ticket, all open at once; the mint would collapse them into the first"
    ),
}

_IN_FLIGHT_READERS: dict[str, str] = {
    _MINT: "the one mint",
    "core/managers.py": "the helper's own definition",
    "loop/scanners/phase_cadence.py": "the cadence scanner asks whether its own periodic task is still running",
    "loop/scanners/architectural_review.py": "the cadence scanner asks whether its own periodic task is still running",
    "core/models/auto_review_dispatch.py": "skips an armed review on purpose, so a re-armed one can be created",
    "core/models/ticket_external_review.py": "returns the review in flight before it reads the forge",
    "core/answering/coordinator_actions.py": "reads the queued planning task to report it; the mint dedupes the create",
    "loop/scanners/docs_refresh.py": "holds while its own task waits for admission; the mint dedupes the create",
}


def _attribute_calls(tree: ast.Module) -> list[ast.Attribute]:
    return [node.func for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]


def task_creators(tree: ast.Module) -> bool:
    return any(
        call.attr == "create"
        and isinstance(call.value, ast.Attribute)
        and call.value.attr == "objects"
        and isinstance(call.value.value, ast.Name)
        and call.value.value.id in {"Task", "task_model"}
        for call in _attribute_calls(tree)
    )


def in_flight_readers(tree: ast.Module) -> bool:
    return any(call.attr == "in_flight_for_phase" for call in _attribute_calls(tree))


def _sites(predicate: Callable[[ast.Module], bool]) -> set[str]:
    return {path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if predicate(tree)}


class TestOneTaskMint:
    def test_task_rows_are_created_only_by_the_mint_and_the_listed_creators(self) -> None:
        assert sorted(_sites(task_creators) - set(_CREATORS)) == []

    def test_the_in_flight_lock_is_read_only_by_the_mint_and_the_listed_readers(self) -> None:
        assert sorted(_sites(in_flight_readers) - set(_IN_FLIGHT_READERS)) == []

    def test_no_listed_site_is_stale(self) -> None:
        assert sorted(set(_CREATORS) - _sites(task_creators)) == []
        assert sorted(set(_IN_FLIGHT_READERS) - _sites(in_flight_readers) - {"core/managers.py"}) == []


class TestTheWalkFiresRed:
    def test_a_planted_create_is_seen(self) -> None:
        assert task_creators(ast.parse("Task.objects.create(ticket=ticket)"))
        assert task_creators(ast.parse("task_model.objects.create(ticket=ticket)"))

    def test_a_planted_in_flight_read_is_seen(self) -> None:
        assert in_flight_readers(ast.parse("Task.objects.in_flight_for_phase(overlay, phase).exists()"))
