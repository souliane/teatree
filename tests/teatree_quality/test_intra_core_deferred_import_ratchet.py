"""Shrink-ratchet for intra-``teatree.core`` deferred (function-scoped) imports.

``teatree.core`` is one tach node holding ~85 loose files plus the ``models`` /
``managers`` / ``modelkit`` sub-packages. Inside a single node tach's acyclic guard
cannot see intra-node cycles, so the FSM transition bodies, gate predicates, and
task-signal injections route their intra-``core`` edges through **function-scoped**
(deferred) imports — invisible to tach, invisible to the human reading the module
header. The sub-layering carves the lowest leaves into their own tach nodes so the
acyclic guard applies *within* ``core``; until the ``models`` / ``managers`` up-edges
are severed too, this ratchet keeps the deferred-import count from growing.

It is a per-file peg ledger (``tests/quality/deferred_import_pegs.toml``
``[intra_core]``, counted by the shared ``src/teatree/quality/deferred_imports.py``
walker): each source file may carry at most its pegged number of function-scoped
``teatree.core`` imports (a file not listed pegs at 0). Over-peg blocks (naming the
file); a count BELOW its peg simply passes, so severing an edge is free and lowering the
entry to bank the headroom stays optional. Per-file keying makes the ledger set-union
mergeable — two disjoint peg bumps never collide, and same-file contention surfaces as a
git textual conflict, not a post-merge red .

The companion ``TestCoreModelkitLayer`` pins the first carve: the
``teatree.core.modelkit`` leaf is declared as a ``depends_on = []`` domain node, and no
top-level ``models -> gates`` edge exists: the Fibonacci-backoff leaf a model
(``local_stack_queue``) imports lives in ``core/modelkit/``. (The remaining
``ticket.py`` gate-predicate edges into ``core/gates/`` are the FSM-transition bodies.)
"""

import ast
import tomllib
from pathlib import Path

import pytest

from teatree.quality.deferred_imports import (
    DEFERRED_IMPORT_LEDGER,
    diff_pegs,
    in_package,
    load_pegs,
    package_deferred_imports,
)
from tests.conformance._src_tree import import_targets

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CORE_ROOT = _REPO_ROOT / "src" / "teatree" / "core"
_MODELS_ROOT = _CORE_ROOT / "models"
_TACH = _REPO_ROOT / "tach.toml"
_PREFIX = "teatree.core"
_MODELS = f"{_PREFIX}.models"
_PEG_TABLE = "intra_core"


def _module_entry(path: str) -> dict[str, object]:
    data = tomllib.loads(_TACH.read_text(encoding="utf-8"))
    return next(m for m in data["modules"] if m["path"] == path)


def _domain_dependencies(entry: dict[str, object]) -> list[str]:
    dependencies = entry.get("depends_on", [])
    assert isinstance(dependencies, list)
    return [str(path) for path in dependencies if _module_entry(str(path))["layer"] == "domain"]


def _under_type_checking(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    while (parent := parents.get(node)) is not None:
        if (
            isinstance(parent, ast.If)
            and isinstance(parent.test, ast.Name)
            and parent.test.id == "TYPE_CHECKING"
            and node in parent.body
        ):
            return True
        node = parent
    return False


def _imports_into(source: Path, prefix: str, *, package: str = _PREFIX, include_type_only: bool = True) -> list[int]:
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    locations: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if any(in_package(target, prefix) for target in import_targets(node, package=package)) and (
            include_type_only or not _under_type_checking(node, parents)
        ):
            locations.append(node.lineno)
    return locations


class TestIntraCoreDeferredImportRatchet:
    def test_no_file_exceeds_its_peg(self) -> None:
        drift = diff_pegs(
            package_deferred_imports(_REPO_ROOT, _PEG_TABLE),
            load_pegs(_PEG_TABLE, toml_path=_REPO_ROOT / DEFERRED_IMPORT_LEDGER),
        )
        assert not drift.over_peg, (
            "intra-teatree.core deferred (function-scoped) imports grew over their per-file peg. A new "
            "function-scoped `from teatree.core... import` hides an intra-core edge from tach's acyclic "
            "guard. Make it a declared tach sub-node edge, or — if the edge is genuinely "
            "load-bearing — bump this file's peg in tests/quality/deferred_import_pegs.toml [intra_core] "
            "with a rationale in the commit message:\n" + "\n".join(drift.over_lines())
        )


class TestCoreModelkitLayer:
    def test_modelkit_declared_as_depends_on_nothing_leaf(self) -> None:
        entry = _module_entry("teatree.core.modelkit")
        assert entry["layer"] == "domain"
        assert _domain_dependencies(entry) == []

    def test_parent_core_declares_modelkit_child(self) -> None:
        parent = _module_entry("teatree.core")
        assert "teatree.core.modelkit" in parent.get("depends_on", [])

    def test_models_no_longer_import_the_fibonacci_gate_leaf(self) -> None:
        # The Fibonacci backoff leaf the local_stack_queue model imports lives under
        # teatree.core.modelkit; a model importing it from the gates path would be a
        # models -> gates edge.
        hits = [
            f"{path.relative_to(_REPO_ROOT)}:{line}"
            for path in sorted(_MODELS_ROOT.rglob("*.py"))
            for line in _imports_into(
                path,
                "teatree.core.gates.fibonacci",
                package=".".join((_MODELS, *path.relative_to(_MODELS_ROOT).parts[:-1])),
            )
        ]
        assert not hits, (
            "a model imports the moved Fibonacci leaf from teatree.core.gates (the severed edge):\n" + "\n".join(hits)
        )

    def test_fibonacci_leaf_lives_under_modelkit_not_gates(self) -> None:
        assert (_CORE_ROOT / "modelkit" / "fibonacci.py").is_file()
        assert not (_CORE_ROOT / "gates" / "fibonacci.py").exists()


class TestCoreModelManagerNodes:
    """Pins the PR-2b carve of the ``models`` / ``managers`` tach sub-nodes.

    ``teatree.core.models`` and ``teatree.core.managers`` are declared tach
    sub-nodes, so the core models↔managers cycle is structurally forbidden by
    ``forbid_circular_dependencies`` rather than merely severed.

    ``models`` depends on ``managers`` (the eager ``objects = XManager()`` edge),
    one-way: ``managers`` may never depend on ``models`` (the pure exception leaf
    ``models.errors`` is its own node so a manager-imported exception edge does
    not pull ``managers`` into the full ``models`` node). The two manager-layer
    helper leaves (``loop_lease_manager`` / ``session_handover_manager``, split out
    of ``managers``) are declared below ``managers`` so it never reaches back up
    into the parent ``teatree.core`` node.
    """

    def test_models_declared_depending_on_managers_one_way(self) -> None:
        entry = _module_entry("teatree.core.models")
        deps = entry.get("depends_on", [])
        assert entry["layer"] == "domain"
        assert "teatree.core.managers" in deps

    def test_managers_never_depends_on_the_models_node(self) -> None:
        entry = _module_entry("teatree.core.managers")
        deps = entry.get("depends_on", [])
        assert entry["layer"] == "domain"
        assert "teatree.core.models" not in deps
        assert "teatree.core" not in deps

    def test_models_errors_is_a_pure_leaf_node(self) -> None:
        entry = _module_entry("teatree.core.models.errors")
        assert entry["layer"] == "domain"
        assert _domain_dependencies(entry) == []

    def test_parent_core_declares_models_and_errors_children(self) -> None:
        parent = _module_entry("teatree.core")
        deps = parent.get("depends_on", [])
        assert "teatree.core.models" in deps
        assert "teatree.core.models.errors" in deps

    def test_managers_has_no_runtime_models_import(self) -> None:
        # The 17 deferred `from teatree.core.models.X import Y` imports inside
        # manager methods became `apps.get_model("core", "Y")`. A runtime
        # `from teatree.core.models...` import in managers.py (top-level OR
        # function-scoped, but not TYPE_CHECKING-guarded) resurrects the forbidden
        # managers→models edge.
        offenders = _imports_into(_CORE_ROOT / "managers.py", _MODELS, include_type_only=False)
        assert not offenders, (
            "managers.py imports the teatree.core.models node at runtime "
            "(use apps.get_model instead):\n" + "\n".join(f"managers.py:{line}" for line in offenders)
        )

    @pytest.mark.parametrize("module", ["managers.py", "managers_task_claim.py", "managers_task_sweeps.py"])
    def test_managers_use_no_model_imports(self, module: str) -> None:
        assert _imports_into(_CORE_ROOT / module, _MODELS) == []

    @pytest.mark.parametrize(
        "statement",
        [
            "from teatree.core.models.task import Task",
            "import teatree.core.models.task as source",
            "from teatree.core import models as source",
            "from .models.task import Task",
            "from . import models as source",
        ],
    )
    def test_model_import_pin_recognizes_type_only_import_forms(self, tmp_path: Path, statement: str) -> None:
        source = tmp_path / "managers_task_claim.py"
        source.write_text(f"from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    {statement}\n", encoding="utf-8")
        assert _imports_into(source, _MODELS) == [3]
        assert _imports_into(source, _MODELS, include_type_only=False) == []
