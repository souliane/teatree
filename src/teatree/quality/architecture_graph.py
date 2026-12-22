"""Measure cycles among tracked source files using Tach's file-level import map."""

import json
import shutil
import sys
import tempfile
from pathlib import Path

from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

TACH_CONFIG = "tach.toml"
IMPORT_LINTER_CONFIG = "pyproject.toml"

# These entry points keep the checkout out of the import path and bypass the CLI's version lookup.
_TACH_CHECK = """
from pathlib import Path

try:
    from tach.cli import tach_check
    from tach.parsing.config import parse_project_config

    root = Path.cwd()
    config = parse_project_config(root)
    if config is None or any(not (root / path).resolve().is_relative_to(root) for path in config.source_roots):
        raise SystemExit(2)
    tach_check(config, root)
except Exception:
    raise SystemExit(2) from None
"""

_IMPORT_LINTER_CHECK = """
import sys
from importlib.machinery import PathFinder
from importlib.util import module_from_spec

try:
    from importlinter import api
    from importlinter.application import use_cases

    config = sys.argv[1]
    options = api.read_configuration(config)
    session = options['session_options']
    if session.get('root_packages') != ['teatree'] or 'contract_types' in session or not options['contracts_options']:
        raise SystemExit(2)
    spec = PathFinder.find_spec('teatree', ['src'])
    if spec is None or not spec.submodule_search_locations:
        raise SystemExit(2)
    # Grimp needs the package location. Its initializer need not run.
    sys.modules['teatree'] = module_from_spec(spec)
    raise SystemExit(0 if use_cases.lint_imports(config, cache_dir=None, is_debug_mode=True) else 1)
except Exception:
    raise SystemExit(2) from None
"""

_BOUNDARY_CHECKS = {"Tach": (TACH_CONFIG, _TACH_CHECK), "Import Linter": (IMPORT_LINTER_CONFIG, _IMPORT_LINTER_CHECK)}
BOUNDARY_CONFIGS = tuple(config for config, _ in _BOUNDARY_CHECKS.values())


def _boundary_outcome(root: Path, config: str, entry: str) -> str:
    if not (root / config).is_file():
        return "unavailable"
    try:
        run = run_allowed_to_fail(
            [sys.executable, "-I", "-c", entry, config], cwd=root, env={}, expected_codes=None, timeout=30
        )
    except (OSError, TimeoutExpired):
        return "unavailable"
    if run.returncode == 0:
        return "passed"
    return "failed" if run.returncode == 1 else "unavailable"


def boundary_check_outcomes(root: Path, tracked: set[str]) -> dict[str, str]:
    if tracked.intersection(BOUNDARY_CONFIGS):
        try:
            with tempfile.TemporaryDirectory(prefix="t3-architecture-") as directory:
                snapshot = Path(directory).resolve()
                for path in tracked - {""}:
                    source = root / path
                    if source.is_relative_to(root) and source.is_file() and source.resolve() == source:
                        target = snapshot / path
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source, target)
                return {
                    tool: _boundary_outcome(snapshot, config, entry)
                    for tool, (config, entry) in _BOUNDARY_CHECKS.items()
                }
        except OSError:
            pass
    return dict.fromkeys(_BOUNDARY_CHECKS, "unavailable")


def _file_graph(root: Path, tracked: set[str]) -> dict[str, set[str]] | None:
    config = root / TACH_CONFIG
    if TACH_CONFIG not in tracked or not config.is_file() or config.resolve() != config:
        return None
    try:
        result = run_allowed_to_fail(
            [sys.executable, "-I", "-m", "tach", "map"], cwd=root, env={}, expected_codes=None, timeout=30
        )
        if result.returncode:
            return None
        payload: dict[str, list[str]] = json.loads(result.stdout)
        return {source: set(targets) & tracked for source, targets in payload.items() if source in tracked}
    except (AttributeError, OSError, TypeError, ValueError, TimeoutExpired):
        return None


def _finish_order(graph: dict[str, set[str]]) -> list[str]:
    seen: set[str] = set()
    order: list[str] = []
    for root, dependencies in graph.items():
        if root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(dependencies))]
        while stack:
            source, targets = stack[-1]
            target = next(targets, None)
            if target is None:
                order.append(source)
                stack.pop()
            elif target not in seen:
                seen.add(target)
                stack.append((target, iter(graph[target])))
    return order


def internal_import_cycle_groups(root: Path, tracked: set[str]) -> int | None:
    graph = _file_graph(root, tracked)
    if graph is None:
        return None
    for target in {target for targets in graph.values() for target in targets} - graph.keys():
        graph[target] = set()

    reverse: dict[str, set[str]] = {node: set() for node in graph}
    for source, targets in graph.items():
        for target in targets:
            reverse[target].add(source)

    seen: set[str] = set()
    cycles = 0
    for node in reversed(_finish_order(graph)):
        if node in seen:
            continue
        pending = [node]
        seen.add(node)
        cyclic = node in graph[node]
        while pending:
            new = reverse[pending.pop()] - seen
            seen.update(new)
            pending.extend(new)
            cyclic |= bool(new)
        cycles += cyclic
    return cycles
