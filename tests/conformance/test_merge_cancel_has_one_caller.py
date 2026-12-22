"""One function takes a request off its merge train or queue, after checking the live car is the factory's own."""

import ast
import re
from pathlib import Path

from tests.conformance._src_tree import python_files

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_CANCEL = "leave_train"
_CANCEL_ENDPOINT = "cancel_merge_when_pipeline_succeeds"
_CANCEL_ROUTE = "auto_merge_cancel"
_CLIENT = "forge_client/gitlab_merge_request.py"
_HOME = "merge_gates/merge_train.py"
_LEAVE_HOME = "core/merge/car_leave.py"
_LEAVE_MODULE = "teatree.core.merge.car_leave"
_QUEUE_LEAVE = "leave_queue"
_QUEUE_CLIENT = "backends/github/merge_queue.py"
_QUEUE_HOME = "backends/github/merge_reads.py"


def _sources() -> dict[str, str]:
    return {path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8") for path in python_files(_SRC)}


def _naming(word: str) -> set[str]:
    return {path for path, text in _sources().items() if word in text}


def _function(path: str, name: str) -> ast.FunctionDef:
    [found] = [
        node
        for node in ast.walk(ast.parse(_sources()[path]))
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    return found


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == name)
            or (isinstance(node.func, ast.Name) and node.func.id == name)
        )
    ]


def _leave_handed_to_the_check(path: str, leave: str) -> None:
    """The one reference to *leave* in *path* is an argument of the call to the shared check-then-leave function."""
    tree = ast.parse(_sources()[path])
    [alias] = [
        name.asname or name.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == _LEAVE_MODULE
        for name in node.names
        if name.name == "leave_own_car"
    ]
    [call] = _calls(tree, alias)
    handed = [
        node
        for argument in call.args
        for node in ast.walk(argument)
        if isinstance(node, ast.Attribute) and node.attr == leave
    ]
    assert len(handed) == 1


def test_the_one_leave_checks_the_live_car_before_it_calls_the_cancel_it_is_handed() -> None:
    home = _function(_LEAVE_HOME, "leave_own_car")
    [check] = _calls(home, "joined_by_the_factory")
    [cancel] = _calls(home, "leave")

    assert check.lineno < cancel.lineno
    assert _sources()[_LEAVE_HOME].count("_leaving.set(") == 1
    assert "_leaving.set(" in ast.unparse(home)


def test_the_cancel_is_named_once_outside_its_client_handed_to_the_one_leave() -> None:
    # A textual read, so a bound-method reference, a getattr string or a module-level caller counts as well.
    assert _naming(_CANCEL) == {_CLIENT, _HOME}
    assert _sources()[_HOME].count(_CANCEL) == 1
    assert _sources()[_CLIENT].count(_CANCEL) == 1
    _leave_handed_to_the_check(_HOME, _CANCEL)


def test_the_queue_leave_is_named_once_outside_its_client_handed_to_the_one_leave() -> None:
    assert _naming(_QUEUE_LEAVE) == {_QUEUE_CLIENT, _QUEUE_HOME}
    assert _sources()[_QUEUE_HOME].count(_QUEUE_LEAVE) == 1
    assert _sources()[_QUEUE_CLIENT].count(_QUEUE_LEAVE) == 1
    _leave_handed_to_the_check(_QUEUE_HOME, _QUEUE_LEAVE)


def test_the_queue_leave_document_is_spelled_once_and_sent_only_by_the_queue_client() -> None:
    assert _naming("dequeuePullRequest") == {"utils/github_merge_queue.py"}
    importing = {
        path
        for path, text in _sources().items()
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.ImportFrom)
        and node.module == "teatree.utils.github_merge_queue"
        and any(name.name == "LEAVE" for name in node.names)
    }
    assert importing == {_QUEUE_CLIENT, "forge_writes/guard.py"}


def test_only_the_client_and_the_write_routes_name_the_cancel_endpoint() -> None:
    assert _naming(_CANCEL_ENDPOINT) == {_CLIENT, "utils/forge_write_routes.py"}
    assert _naming(_CANCEL_ROUTE) == {"forge_writes/guard.py", "forge_writes/routes.py", "utils/forge_write_routes.py"}


def test_the_write_guard_admits_a_queue_leave_only_while_the_one_leave_holds_a_car_it_checked() -> None:
    # The queue leave names a node, not a car, so the guard reads the car the one leave checked a call earlier.
    queue_write = _function("forge_writes/guard.py", "_gated_queue_write")

    assert "LEAVE" in ast.unparse(queue_write)
    assert _calls(queue_write, "car_being_left")


def test_the_write_guard_checks_the_car_before_any_cancel_goes_out() -> None:
    vet = _function("forge_writes/guard.py", "_vet_cancel")

    assert _CANCEL_ROUTE in ast.unparse(vet)
    assert _calls(vet, "joined_by_the_factory")
    assert _calls(vet, "_refuse")


def test_the_train_car_endpoint_is_spelled_once() -> None:
    spelled = {path for path, text in _sources().items() if "merge_trains/merge_requests/{" in text}

    assert spelled == {"utils/repo_argument.py"}


def test_whether_the_factory_knows_its_own_car_is_read_from_its_join_record_alone() -> None:
    # A live car, such as a queue standing's, is read anywhere; the car of the factory's join record only at its home.
    record = re.compile(r"\bFactoryJoin\b|\bfactory_join(_at)?\b|merge_train_scanned_text")
    car = re.compile(r"""\.car\b|["']car["']|\bcar=""")
    reading = {path for path, text in _sources().items() if record.search(text) and car.search(text)}

    assert reading == {"core/merge/train_scan.py"}
    assert _calls(_function(_HOME, "read_train"), "own_car_unknown")
    assert _calls(_function(_QUEUE_HOME, "queue_hold"), "own_car_unknown")


def test_the_unknown_own_car_is_said_in_one_sentence() -> None:
    assert _naming("could not identify its own car") == {"core/merge/train_scan.py"}
    assert _sources()["core/merge/train_scan.py"].count("could not identify its own car") == 1


def test_whether_a_merge_is_armed_is_decided_once_on_the_train_module() -> None:
    home = _sources()[_HOME]

    assert home.count("merge_when_pipeline_succeeds") == 1
    assert home.count("_RIDING_STATUSES") == 2
    for caller in ("read_train", "auto_merge_armed"):
        assert _calls(_function(_HOME, caller), "_armed")
