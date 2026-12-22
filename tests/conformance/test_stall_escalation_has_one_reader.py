"""A stall names its error and route from one reader, and every stall verdict passes it."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
READER = "teatree/core/models/stall_escalation.py"


def _verdicts(root: Path) -> dict[str, bool]:
    """Each module calling ``requeue_verdict``, and whether every such call passes ``stall_facts``."""
    found: dict[str, bool] = {}
    for path in python_files(root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "requeue_verdict":
                module = str(path.relative_to(root))
                passes = any(keyword.arg == "stall_facts" for keyword in node.keywords)
                found[module] = found.get(module, True) and passes
    return found


def _stall_facts_builders(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "StallFacts"
    }


def test_every_stall_verdict_passes_the_one_reader() -> None:
    verdicts = _verdicts(SRC)

    assert {module for module, passes in verdicts.items() if not passes} == set()
    assert _stall_facts_builders(SRC) == {READER}


def test_the_scan_sees_a_verdict_without_the_reader(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("requeue_verdict(ticket_id=1, phase='coding')\n", encoding="utf-8")

    assert _verdicts(tmp_path) == {"second.py": False}


def test_the_ladder_builds_one_halt_excerpt_for_both_briefs() -> None:
    sources = [
        path.name
        for path in (SRC / "teatree/started_tickets").glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value == "halt reason"
    ]
    assert sources == ["halt_diagnostics.py"]
    assert _functions_calling(SRC / "teatree/started_tickets/ladder.py", "halt_excerpt") == {"_investigate", "_rerun"}


def test_dispatch_and_recovery_share_the_ordered_skill_lookup() -> None:
    users = set()
    for module in ("teatree/agents/skill_routing.py", "teatree/incidents/route_fallback.py"):
        tree = ast.parse((SRC / module).read_text())
        if any(isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "route" for node in ast.walk(tree)):
            users.add(module)
    assert users == {"teatree/agents/skill_routing.py", "teatree/incidents/route_fallback.py"}


def test_dispatch_and_the_stall_preview_use_the_same_route_selector() -> None:
    for module, caller in (("harness_dispatch", "resolve_dispatch_harness"), ("stall_route", "alternative")):
        tree = ast.parse((SRC / "teatree/agents" / f"{module}.py").read_text())
        (function,) = (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == caller)
        assert any(
            isinstance(node, ast.Call) and getattr(node.func, "id", "") == "select_dispatch_route"
            for node in ast.walk(function)
        )


def _functions_calling(module: Path, name: str) -> set[str]:
    return {
        function.name
        for function in ast.walk(ast.parse(module.read_text(encoding="utf-8")))
        if isinstance(function, ast.FunctionDef)
        and any(
            isinstance(node, ast.Call) and name in {getattr(node.func, "id", ""), getattr(node.func, "attr", "")}
            for node in ast.walk(function)
        )
    }


def test_a_halt_records_its_route_through_one_writer_and_one_reader() -> None:
    labels = {
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value == "recovery route"
    }
    assert labels == {READER}
    assert _functions_calling(SRC / "teatree/loop/transient_requeue_halt.py", "route_record") == {"_stamp_halt"}
    assert _functions_calling(SRC / "teatree/core/factory/halted_retries.py", "recorded_route") == {
        "halted_retry_signals"
    }


def test_the_default_and_a_route_candidate_pass_one_eligibility_check_before_they_are_built() -> None:
    dispatch = SRC / "teatree/agents/harness_dispatch.py"
    assert _functions_calling(dispatch, "select_harness") == {"_venue_selection", "_registered_route_spec"}
    assert _functions_calling(dispatch, "_venue_selection") == {
        "_eligible_candidate",
        "_refuse_a_default_that_cannot_run",
    }


def test_every_attempt_records_the_model_its_dispatch_selected() -> None:
    recorded = [
        ast.unparse(keyword.value)
        for path in python_files(SRC / "teatree/agents")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "DispatchProvenance"
        for keyword in node.keywords
        if keyword.arg == "selected_model"
    ]
    assert recorded
    assert all("recorded_model" in value for value in recorded)
