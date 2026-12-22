"""A CLI run resumes or starts only a session the lineage hands it: one builder names it, one module issues it."""

import ast
from pathlib import Path

from tests.conformance._src_tree import parsed_file, python_files, relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
OPTIONS_BUILDER = "teatree/agents/_runner_options.py"
LINEAGE = "teatree/agents/session_lineage.py"
_NAMING = {"resume", "session_id"}


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [node for node in walk_nodes(tree) if isinstance(node, ast.Call)]


def _name(call: ast.Call) -> str:
    return getattr(call.func, "attr", "") or getattr(call.func, "id", "")


def _names_a_session(call: ast.Call) -> bool:
    return _name(call) in {"ClaudeAgentOptions", "replace"} and any(kw.arg in _NAMING for kw in call.keywords)


def _issues(call: ast.Call) -> bool:
    return _name(call) == "issue" and getattr(call.func, "value", None) is not None and "objects" in ast.unparse(call)


def test_one_builder_names_the_session_a_run_resumes_or_starts_and_only_the_lineage_issues_one() -> None:
    modules = relative_modules(SRC)

    naming = {path for path, tree in modules.items() if any(map(_names_a_session, _calls(tree)))}
    issuing = {path for path, tree in modules.items() if any(map(_issues, _calls(tree)))}

    assert (naming, issuing) == ({OPTIONS_BUILDER}, {LINEAGE})


def _guarded_by_the_cli_lane(node: ast.AST) -> bool:
    return isinstance(node, ast.IfExp) and isinstance(node.test, ast.Call) and _name(node.test) == "starts_a_cli_child"


#: The transcript keep set reads what was issued on every lane; it issues and resumes nothing.
KEEP_SET = "conversations_open_work_resumes"


def test_the_lineage_issues_and_trusts_a_session_only_on_a_lane_that_starts_a_cli_child() -> None:
    tree = ast.parse((SRC / LINEAGE).read_text(encoding="utf-8"))
    deciding = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name != KEEP_SET]
    owned = [call for function in deciding for call in _calls(function) if _name(call) in {"issue", "issued_to"}]
    guarded = {id(call) for node in walk_nodes(tree) if _guarded_by_the_cli_lane(node) for call in _calls(node.body)}

    assert owned
    assert [ast.unparse(call) for call in owned if id(call) not in guarded] == []


REGISTRY_PREDICATE = "teatree/agents/harness_registry.py::starts_a_cli_child"
#: Whether a route is dispatchable at all: there an unknown lane is no route, so it reads the spec it resolved.
ROUTE_AVAILABILITY = "teatree/agents/harness_dispatch.py::_dispatchable_off_lane"


def _tells_a_cli_lane_from_its_name(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    reads_the_flag = any(
        isinstance(node, ast.Attribute) and node.attr == "spawns_cli_child" for node in ast.walk(function)
    )
    return reads_the_flag and any(_name(call) == "resolve_harness_spec" for call in _calls(function))


def test_only_the_registry_tells_from_a_lane_name_whether_it_starts_a_cli_child() -> None:
    deciding = {
        f"{path.relative_to(SRC)}::{node.name}"
        for path in python_files(SRC)
        for node in walk_nodes(parsed_file(path))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _tells_a_cli_lane_from_its_name(node)
    }

    assert deciding == {REGISTRY_PREDICATE, ROUTE_AVAILABILITY}
