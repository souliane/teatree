"""Free memory is parsed by two readers, and the admission memory line is defined in one module beside its sampler."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

LINE_HOME = "core/admission/measured_admission.py"
SAMPLER = "core/admission/measured_host.py"
RAM_PROBE = "utils/ram_probe.py"
_MEMINFO_KEYS = frozenset({"MemAvailable", "MemAvailable:"})
_MEMORY_KEYS = ("memory.available", "memory.total")


def _modules(root: Path) -> list[tuple[str, ast.Module]]:
    return [(str(path.relative_to(root)), tree) for path, tree in parsed_modules(root)]


def _names_seats(node: ast.AST) -> bool:
    return any(isinstance(inner, ast.Name) and inner.id == "seats" for inner in ast.walk(node))


def meminfo_readers(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value in _MEMINFO_KEYS
    }


def seat_scaled_lines(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult) and _names_seats(node)
    }


def danger_line_writers(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Subscript)
            and isinstance(target.slice, ast.Constant)
            and target.slice.value == "danger"
            for target in node.targets
        )
    }


def memory_metric_readers(root: Path) -> set[str]:
    return {
        path
        for path, tree in _modules(root)
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
        and node.slice.value.endswith(_MEMORY_KEYS)
    }


def test_free_memory_is_parsed_by_the_admission_sampler_and_the_ram_probe_only() -> None:
    assert meminfo_readers(SRC_DIR) == {SAMPLER, RAM_PROBE}


def test_only_the_admission_line_home_scales_a_line_by_the_seats_to_add() -> None:
    assert seat_scaled_lines(SRC_DIR) == {LINE_HOME}


def test_only_the_admission_line_home_writes_a_danger_line() -> None:
    assert danger_line_writers(SRC_DIR) == {LINE_HOME}


def test_the_memory_metrics_are_read_by_the_line_home_and_its_sampler_only() -> None:
    assert memory_metric_readers(SRC_DIR) == {LINE_HOME, SAMPLER}


def test_each_scan_sees_a_second_definition(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "free = meminfo['MemAvailable']\nseen = metrics['memory.available'].value\n"
        "line = reserve + share * seats\ninputs[name]['danger'] = line\n",
        encoding="utf-8",
    )

    assert meminfo_readers(tmp_path) == {"second.py"}
    assert seat_scaled_lines(tmp_path) == {"second.py"}
    assert danger_line_writers(tmp_path) == {"second.py"}
    assert memory_metric_readers(tmp_path) == {"second.py"}
