"""Shared per-file deferred-import counter + peg ledger (the intra-package ratchets).

A function-scoped ``from teatree.<pkg>... import`` hides an intra-package edge
from tach's acyclic guard (tach cannot see cycles WITHIN a single node). The
per-file peg map ``deferred_import_pegs.toml`` records how many such deferred
imports each source file may carry; a file not listed pegs at 0. Over-peg blocks
(name the file), under-peg banks (lower the entry). Per-file keying makes the
ledger set-union mergeable: two disjoint per-file peg bumps never collide, and
same-file contention surfaces as a git textual conflict instead of a post-merge
red — the property a single ``_FROZEN`` integer could not offer.

Extracted from the two duplicated AST walkers in the intra-core / intra-loop
ratchet tests so the counting logic has one home.
"""

import ast
import dataclasses
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

DEFERRED_IMPORT_LEDGER = "tests/quality/deferred_import_pegs.toml"
_PEG_PACKAGES = {"intra_core": "core", "intra_loop": "loop"}


def _in_function_scope(node: ast.AST, parents: Mapping[ast.AST, ast.AST]) -> bool:
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, ast.FunctionDef | ast.AsyncFunctionDef):
            return True
        cur = parents.get(cur)
    return False


def in_package(module: str, prefix: str) -> bool:
    """Whether *module* is *prefix* itself or something under it.

    A bare ``startswith`` reads `teatree.loops.enable_verdict` as intra-`teatree.loop`,
    because the sibling package's name has the prefix as a string prefix. That charges a
    cross-package import to the wrong ratchet, so the file's peg has to absorb an edge
    that ratchet does not govern.
    """
    return module == prefix or module.startswith(f"{prefix}.")


def count_deferred_imports(source: Path, prefix: str) -> int:
    """Function-scoped imports in *source* whose target module is inside the *prefix* package."""
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if in_package(node.module or "", prefix) and _in_function_scope(node, parents):
                count += 1
        elif isinstance(node, ast.Import) and _in_function_scope(node, parents):
            count += sum(1 for alias in node.names if in_package(alias.name, prefix))
    return count


def per_file_counts(paths: Iterable[Path], prefix: str, *, repo_root: Path) -> dict[str, int]:
    """Map ``<repo-relative path> -> deferred-import count`` for every file with a nonzero count."""
    counts: dict[str, int] = {}
    for py in sorted(paths):
        if not py.is_file() or py.resolve() != py:
            continue
        n = count_deferred_imports(py, prefix)
        if n:
            counts[py.relative_to(repo_root).as_posix()] = n
    return counts


def load_pegs(table: str, *, toml_path: Path) -> dict[str, int]:
    """Load the ``[<table>]`` peg map from the ledger TOML (unlisted files peg at 0)."""
    return _table_pegs(tomllib.loads(toml_path.read_text(encoding="utf-8")), table)


def package_deferred_imports(root: Path, table: str, *, tracked: set[str] | None = None) -> dict[str, int]:
    package = _PEG_PACKAGES[table]
    source = root / "src" / "teatree" / package
    paths = (
        source.rglob("*.py")
        if tracked is None
        else (root / path for path in tracked if (root / path).is_relative_to(source) and path.endswith(".py"))
    )
    return per_file_counts(paths, f"teatree.{package}", repo_root=root)


def _table_pegs(data: Mapping[str, object], table: str) -> dict[str, int]:
    entries = data.get(table, {})
    if not isinstance(entries, dict) or any(type(peg) is not int or peg < 0 for peg in entries.values()):
        msg = f"{table} must map paths to non-negative integer pegs"
        raise ValueError(msg)
    return {str(path): int(peg) for path, peg in entries.items()}


@dataclasses.dataclass(frozen=True)
class PegDrift:
    """The one-sided verdict: the files that exceed their peg, and nothing else.

    There is deliberately no under-peg surface. A ledger that also reported the
    files sitting BELOW their peg gave a ratchet something to assert on, and the
    assertion turned every severed edge and every resolved marker red until the
    entry was hand-edited downward — a mechanical tax on the exact direction the
    ledger exists to encourage. Lowering an entry to bank the headroom stays
    welcome; it is no longer compulsory, and it is no longer expressible here.
    """

    over_peg: tuple[tuple[str, int, int], ...]

    @property
    def ok(self) -> bool:
        return not self.over_peg

    def over_lines(self) -> list[str]:
        return [f"  - {path}: {live} deferred import(s) over its peg of {peg}" for path, live, peg in self.over_peg]


def diff_pegs(live: Mapping[str, int], pegs: Mapping[str, int]) -> PegDrift:
    """The per-file counts that EXCEED their peg (a file absent from either side pegs at 0)."""
    over = [
        (path, live.get(path, 0), pegs.get(path, 0))
        for path in sorted(set(live) | set(pegs))
        if live.get(path, 0) > pegs.get(path, 0)
    ]
    return PegDrift(over_peg=tuple(over))


def measure_deferred_imports(root: Path, tracked: set[str]) -> dict[str, int]:
    if DEFERRED_IMPORT_LEDGER not in tracked:
        return {}
    ledger = root / DEFERRED_IMPORT_LEDGER
    try:
        if not ledger.is_file() or ledger.resolve() != ledger:
            return {}
        tables = tomllib.loads(ledger.read_text(encoding="utf-8"))
        if not _PEG_PACKAGES.keys() <= tables.keys():
            return {}
        pegs_by_package = {table: _table_pegs(tables, table) for table in _PEG_PACKAGES}
    except (OSError, ValueError):
        return {}
    imports = pegs_total = over_peg_files = 0
    for table, pegs in pegs_by_package.items():
        counts = package_deferred_imports(root, table, tracked=tracked)
        imports += sum(counts.values())
        pegs_total += sum(pegs.values())
        over_peg_files += len(diff_pegs(counts, pegs).over_peg)
    return {
        "deferred_imports": imports,
        "deferred_import_pegs": pegs_total,
        "deferred_import_over_peg_files": over_peg_files,
    }
