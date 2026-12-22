"""Pre-commit hook: enforce module-level architectural health.

Checks staged Python files for:
- Files exceeding a LOC threshold (default 500)
- Too many module-level functions (default 10) — prefer methods on classes
- untyped ``dict``-of-``object`` annotations — prefer typed dataclasses/TypedDict

Files already over the cap at HEAD are grandfathered but ratcheted: they may
only SHRINK. A commit that grows an over-cap file (LOC or function
count) is blocked, so a god-module can never re-accrete after a split.

Scope is the first-party Python tree: ``src/`` plus the ``hooks/`` and
``scripts/`` hook/tool code (``_FIRST_PARTY_PREFIXES``). Tests and
third-party/vendored paths are excluded. One shared predicate (``_is_first_party``)
gates both the staged-mode and diff-mode file scans so the two never diverge.

Two entry paths share one ratchet predicate. The default (no args) path runs
per-commit over staged files (``git diff --cached``) and measures the INDEX
blob — the version being committed, which an unstaged edit is not part of —
where a merge commit is exempt because a merge brings both parents' growth into
one commit and the per-commit comparison would false-flag it.
The ``--from-ref <base>`` path runs over the PR's whole ``base..HEAD`` range and
measures the working tree, which IS the PR head in that context —
the bypass-proof CI twin; the range is computed once base-to-head, NOT
per-commit, so the merge-commit false-positive the staged-mode exemption works
around never arises and no merge exemption is needed in this mode.

See: teatree codebase audit findings
"""

import argparse
import ast
import dataclasses
import pathlib
import re
from collections.abc import Iterable

from teatree.quality.debt_delta import suppression_findings
from teatree.quality.direct_db_use import direct_db_uses
from teatree.utils import work_tree
from teatree.utils.run import run_allowed_to_fail

MAX_LOC = 500
MAX_MODULE_FUNCTIONS = 10

_RENAME_FIELDS = 2
_SINGLE_PATH_FIELD = 1

# First-party Python the ratchet scans. ``src/`` is the package; ``hooks/`` and
# ``scripts/`` are the first-party hook/tool code, held to the same caps. One
# shared predicate keeps staged-mode and diff-mode scope identical.
_FIRST_PARTY_PREFIXES = ("src/", "hooks/", "scripts/")

# Auto-generated Django migrations are exempt from the module-health caps: a
# squashed start migration legitimately captures a whole app's schema in one
# file and cannot be "split by concern" (Django runs a migration as one unit).
# This mirrors their exclusion from coverage, ruff E501, and the jscpd scan.
_MIGRATIONS_SEGMENT = "/migrations/"


def _is_first_party(path: str) -> bool:
    return path.startswith(_FIRST_PARTY_PREFIXES) and _MIGRATIONS_SEGMENT not in path


# Assembled from a suffix constant rather than spelled out, so this detector —
# which is itself first-party code the module-health scan reads — never flags
# its OWN pattern definitions or messages as offending annotations.
_OBJECT_SUFFIX = "object]"
_DICT_OBJECT_PATTERNS = [
    f"dict[str, {_OBJECT_SUFFIX}",
    f"Dict[str, {_OBJECT_SUFFIX}",
]


def _is_merge_commit() -> bool:
    result = run_allowed_to_fail(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        expected_codes=None,
    )
    return result.returncode == 0


def _tree() -> work_tree.WorkTree:
    """The work tree this project sits in, resolved once per working directory.

    Every path literal in this module (``_FIRST_PARTY_PREFIXES``, the working-tree
    reads) is relative to the PROJECT root, so the names git hands back must be
    too. Bare, they are relative to the work-tree TOP, which is a different
    directory whenever the project is vendored inside a fork — and then
    ``_is_first_party`` rejects every staged file and the ratchet passes having
    measured nothing. prek runs each project's hooks from its own root, which is
    what makes the cwd the right anchor here and in a consumer repo alike.
    """
    return work_tree.for_cwd()


def _staged_python_files() -> list[str]:
    names = _tree().staged_names("--diff-filter=ACMR", "--", "*.py")
    return [f for f in names if _is_first_party(f)]


def _head_paths() -> dict[str, str]:
    """Map each staged path to its pre-rename path at HEAD.

    A renamed file (``R``) compares against its source path at HEAD so the
    grandfather/ratchet logic follows the move instead of treating the new
    path as a fresh over-cap file. Non-renamed files map to themselves.
    """
    out = _tree().run("diff", "--cached", "--relative", "--name-status", "-M", "--diff-filter=ACMR", "--", "*.py")
    mapping: dict[str, str] = {}
    for line in out.strip().splitlines():
        status, *paths = line.split("\t")
        if status.startswith("R") and len(paths) == _RENAME_FIELDS:
            old_path, new_path = paths
            mapping[new_path] = old_path
        elif len(paths) == _SINGLE_PATH_FIELD:
            mapping[paths[0]] = paths[0]
    return mapping


def _loc_of(source: str) -> int:
    return sum(1 for line in source.splitlines() if line.strip() and not line.strip().startswith("#"))


@dataclasses.dataclass(frozen=True, slots=True)
class OverCapGrowth:
    """A growth the shrink ratchet refuses: an already-over-cap file getting bigger."""

    path: str
    loc: int
    baseline_loc: int
    cap: int

    @property
    def net_growth(self) -> int:
        return self.loc - self.baseline_loc


def over_cap_growth(filepath: str, *, source: str, baseline_source: str) -> OverCapGrowth | None:
    """The ratchet's pending refusal for *filepath*, or ``None`` when it would not fire.

    The edit-time advisory's entry point: it holds two file bodies, where the
    commit-stage ratchet already holds the measured counts.
    """
    return growth_from_loc(filepath, loc=_loc_of(source), baseline_loc=_loc_of(baseline_source))


def growth_from_loc(filepath: str, *, loc: int, baseline_loc: int) -> OverCapGrowth | None:
    """The same verdict from counts already taken — the one predicate both callers share.

    A file crossing the cap for the FIRST time is not a ratchet growth: it gets the
    split-by-concern message instead, because there is no grandfathered baseline to
    shrink back to.
    """
    if not _is_first_party(filepath) or loc <= MAX_LOC or baseline_loc <= MAX_LOC or loc <= baseline_loc:
        return None
    return OverCapGrowth(path=filepath, loc=loc, baseline_loc=baseline_loc, cap=MAX_LOC)


def over_cap_growth_message(growth: OverCapGrowth) -> str:
    """The extract-first remedy, quantified by how much code must come out.

    The ``Over-cap files may only shrink`` clause is load-bearing — the unbacked-claim
    scanner and the rules eval both key on it.
    """
    return (
        f"{growth.loc} LOC, up from {growth.baseline_loc} (over the {growth.cap} cap) — "
        f"net +{growth.net_growth}. Over-cap files may only shrink — extract first: move at "
        f"least {growth.net_growth} LOC of an in-concern helper out to a sibling module in "
        f"this same change (docs/module-health.md)."
    )


def _working_tree_source(filepath: str) -> str:
    try:
        return pathlib.Path(filepath).read_text(encoding="utf-8")
    except OSError:
        return ""


def _show_at_ref(filepath: str, ref: str) -> str | None:
    """The file's content at *ref*, or ``None`` when the ref does not carry it.

    An EMPTY *ref* reads the INDEX (``git show :<path>``) — git's own spelling
    for "the version being committed".
    """
    return _tree().blob(ref, filepath)


def _staged_source(filepath: str) -> str:
    """The version of *filepath* the commit will contain: the INDEX blob.

    The working tree is a DIFFERENT snapshot — an unstaged edit belongs to no
    commit — so measuring it judged code the commit does not carry while the
    diff it is compared against (``git diff --cached``) came from the index. The
    working tree is the fallback only when the blob cannot be read.
    """
    staged = _show_at_ref(filepath, "")
    return staged if staged is not None else _working_tree_source(filepath)


def _count_loc_at_ref(filepath: str, ref: str) -> int:
    source = _show_at_ref(filepath, ref)
    return _loc_of(source) if source is not None else 0


def _count_module_level_functions_at_ref(filepath: str, ref: str) -> list[str]:
    source = _show_at_ref(filepath, ref)
    if source is None:
        return []
    return module_functions(source)


def _count_loc_at_head(filepath: str) -> int:
    return _count_loc_at_ref(filepath, "HEAD")


def _count_module_level_functions_at_head(filepath: str) -> list[str]:
    return _count_module_level_functions_at_ref(filepath, "HEAD")


def module_functions(source: str | ast.Module) -> list[str]:
    names: list[str] = []

    def collect(scope: ast.AST) -> None:
        for node in ast.iter_child_nodes(scope):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.append(node.name)
            elif not isinstance(node, (ast.ClassDef, ast.expr)):
                collect(node)

    try:
        collect(ast.parse(source) if isinstance(source, str) else source)
    except SyntaxError:
        return []
    return names


def _added_line_numbers(filepath: str, head_path: str) -> set[int] | None:
    """Return the set of line numbers added/modified in the staged version, or None for new files."""
    paths = [head_path, filepath] if head_path != filepath else [filepath]
    out = _tree().run("diff", "--cached", "-U0", "-M", "--", *paths)
    if not out:
        return None
    added: set[int] = set()
    for match in re.finditer(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", out):
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) else 1
        added.update(range(start, start + count))
    return added


def _find_dict_object_annotations(source: str) -> list[tuple[int, str]]:
    findings: list[tuple[int, str]] = []
    for line_num, line in enumerate(source.splitlines(), 1):
        stripped = line.strip()
        # Skip type alias definitions — they ARE the fix
        if stripped.startswith("type ") and "=" in stripped:
            continue
        if any(pattern in line for pattern in _DICT_OBJECT_PATTERNS):
            findings.append((line_num, stripped))
    return findings


def _file_violations(
    filepath: str, source: str, prev_loc: int, prev_funcs: list[str], added_lines: set[int] | None
) -> list[str]:
    """Apply the shrink ratchet to one file's current vs previous state.

    ``prev_loc`` / ``prev_funcs`` are the file's measurements at the comparison
    baseline (HEAD for staged-mode, the base ref for diff-mode). ``source`` is
    the CURRENT side the caller resolved: the INDEX blob in staged mode (the
    version being committed) and the working tree in diff mode (the PR head).
    ``filepath`` names the file in the messages only.
    """
    violations: list[str] = []

    loc = _loc_of(source)
    growth = growth_from_loc(filepath, loc=loc, baseline_loc=prev_loc)
    if loc > MAX_LOC and prev_loc <= MAX_LOC:
        violations.append(f"  {filepath}: {loc} LOC (max {MAX_LOC}). Split by concern.")
    elif growth is not None:
        violations.append(f"  {filepath}: {over_cap_growth_message(growth)}")

    functions = module_functions(source)
    if len(functions) > MAX_MODULE_FUNCTIONS:
        names = ", ".join(functions[:5])
        if len(prev_funcs) <= MAX_MODULE_FUNCTIONS:
            violations.append(
                f"  {filepath}: {len(functions)} module-level functions "
                f"(max {MAX_MODULE_FUNCTIONS}). Move to a class. Examples: {names}"
            )
        elif len(functions) > len(prev_funcs):
            violations.append(
                f"  {filepath}: {len(functions)} module-level functions, "
                f"up from {len(prev_funcs)} (over the {MAX_MODULE_FUNCTIONS} cap). "
                f"Over-cap files may only shrink — move a function to a class. Examples: {names}"
            )

    for line_num, _line in _find_dict_object_annotations(source):
        if added_lines is None or line_num in added_lines:
            violations.append(
                f"  {filepath}:{line_num}: dict[str, {_OBJECT_SUFFIX} — use a dataclass or TypedDict instead"
            )

    return violations


def _merge_base(base_ref: str) -> str:
    result = run_allowed_to_fail(
        ["git", "merge-base", base_ref, "HEAD"],
        expected_codes=None,
    )
    sha = result.stdout.strip()
    return sha or base_ref


def _range_python_files(merge_base: str) -> list[str]:
    out = _tree().run("diff", "--relative", "--name-only", "--diff-filter=ACMR", f"{merge_base}..HEAD", "--", "*.py")
    return [f for f in out.strip().splitlines() if _is_first_party(f)]


def _range_paths(merge_base: str) -> dict[str, str]:
    """Map each changed path in ``merge_base..HEAD`` to its pre-change path at the merge-base."""
    out = _tree().run(
        "diff", "--relative", "--name-status", "-M", "--diff-filter=ACMR", f"{merge_base}..HEAD", "--", "*.py"
    )
    mapping: dict[str, str] = {}
    for line in out.strip().splitlines():
        status, *paths = line.split("\t")
        if status.startswith("R") and len(paths) == _RENAME_FIELDS:
            old_path, new_path = paths
            mapping[new_path] = old_path
        elif len(paths) == _SINGLE_PATH_FIELD:
            mapping[paths[0]] = paths[0]
    return mapping


def _range_added_line_numbers(filepath: str, base_path: str, merge_base: str) -> set[int] | None:
    paths = [base_path, filepath] if base_path != filepath else [filepath]
    out = _tree().run("diff", "-U0", "-M", f"{merge_base}..HEAD", "--", *paths)
    if not out:
        return None
    added: set[int] = set()
    for match in re.finditer(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", out):
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) else 1
        added.update(range(start, start + count))
    return added


def run_diff_mode(base_ref: str) -> int:
    """Ratchet the whole ``base_ref..HEAD`` range (the bypass-proof CI twin).

    Resolves the merge-base of ``base_ref`` and ``HEAD`` ONCE and uses it as the
    single comparison reference for both the changed-file diff AND the baseline
    LOC/function reads. Reading the baseline at the literal ``base_ref`` tip while
    diffing three-dot (merge-base relative) disagrees when main has diverged and
    independently edited a file — main's own edits then get mis-attributed to the
    branch and a legitimate ratchet-compliant shrink false-blocks.

    The PR diff is taken once over the range, NOT per-commit, so the
    merge-commit false-positive the staged-mode exemption guards against never
    arises here — no merge exemption is needed in this mode.
    """
    merge_base = _merge_base(base_ref)
    base_paths = _range_paths(merge_base)
    violations: list[str] = []
    for filepath in _range_python_files(merge_base):
        base_path = base_paths.get(filepath, filepath)
        violations.extend(
            _file_violations(
                filepath,
                _working_tree_source(filepath),
                _count_loc_at_ref(base_path, merge_base),
                _count_module_level_functions_at_ref(base_path, merge_base),
                _range_added_line_numbers(filepath, base_path, merge_base),
            )
        )
    return _report(violations)


def _run_staged() -> int:
    if _is_merge_commit():
        return 0

    files = _staged_python_files()
    if not files:
        return 0

    head_paths = _head_paths()
    violations: list[str] = []
    for filepath in files:
        head_path = head_paths.get(filepath, filepath)
        violations.extend(
            _file_violations(
                filepath,
                _staged_source(filepath),
                _count_loc_at_head(head_path),
                _count_module_level_functions_at_head(head_path),
                _added_line_numbers(filepath, head_path),
            )
        )
    return _report(violations)


def _report(violations: list[str]) -> int:
    if not violations:
        return 0
    print("Module health violations:")
    print()
    for v in violations:
        print(v)
    print()
    print(
        "Fix these before committing. Split the file by concern, move\n"
        f"module-level functions to a class, or replace dict[str, {_OBJECT_SUFFIX}\n"
        "with a typed dataclass / TypedDict. There is no bypass — refactor\n"
        "before the commit lands."
    )
    return 1


@dataclasses.dataclass(slots=True)
class PackageTotals:
    loc: int = 0
    modules: int = 0
    functions: int = 0
    suppressions: int = 0

    def add(self, other: "PackageTotals") -> None:
        self.loc += other.loc
        self.modules += other.modules
        self.functions += other.functions
        self.suppressions += other.suppressions

    def __str__(self) -> str:
        return f"LOC={self.loc} modules={self.modules} functions={self.functions} suppressions={self.suppressions}"


@dataclasses.dataclass(slots=True)
class ModuleHealth:
    packages: dict[str, PackageTotals] = dataclasses.field(default_factory=dict)
    total: PackageTotals = dataclasses.field(default_factory=PackageTotals)
    over_cap: list[str] = dataclasses.field(default_factory=list)
    measured_files: set[str] = dataclasses.field(default_factory=set)
    direct_db_uses: int | None = 0

    def add_source(self, path: str, source: str) -> None:
        try:
            tree = ast.parse(source, filename=path)
        except SyntaxError:
            tree = None
        self.measured_files.add(path)
        if tree is None:
            self.direct_db_uses = None
        elif self.direct_db_uses is not None:
            self.direct_db_uses += direct_db_uses(tree)
        counts = PackageTotals(
            loc=_loc_of(source),
            modules=1,
            functions=len(module_functions(tree)) if tree is not None else 0,
            suppressions=len(suppression_findings(path, source)),
        )
        self.total.add(counts)
        self.packages.setdefault(pathlib.Path(path).parent.as_posix(), PackageTotals()).add(counts)
        if counts.loc > MAX_LOC:
            self.over_cap.append(f"  {path}: {counts.loc} LOC (cap {MAX_LOC})")
        if counts.functions > MAX_MODULE_FUNCTIONS:
            self.over_cap.append(f"  {path}: {counts.functions} module-level functions (cap {MAX_MODULE_FUNCTIONS})")


def measure_module_health(root: pathlib.Path, *, paths: Iterable[str] | None = None) -> ModuleHealth:
    root = root.resolve()
    if paths is None:
        paths = (
            path.relative_to(root).as_posix()
            for prefix in _FIRST_PARTY_PREFIXES
            for path in (root / prefix).rglob("*.py")
        )
    result = ModuleHealth()
    for path in sorted(paths):
        source_file = root / path
        if (
            _is_first_party(path)
            and source_file.suffix == ".py"
            and source_file.is_file()
            and source_file.resolve() == source_file
        ):
            result.add_source(path, source_file.read_text(encoding="utf-8"))
    return result


def run_debt_report() -> int:
    """List every first-party module already over a cap — advisory, never blocks."""
    report = measure_module_health(pathlib.Path.cwd())
    rows = report.over_cap
    print("Package structure:")
    for package, counts in sorted(report.packages.items()):
        print(f"  {package}: {counts}")
    if not rows:
        print(
            f"Module health debt: none — no first-party module is over "
            f"the {MAX_LOC} LOC / {MAX_MODULE_FUNCTIONS} function caps."
        )
        return 0
    print(f"Module health debt ({len(rows)} grandfathered over-cap entries) — advisory, nothing is blocked:")
    print()
    for row in rows:
        print(row)
    print()
    print(
        "These are already over the cap and are ratcheted to shrink-only. A PR\n"
        "that touches one may not GROW it; burn them down deliberately rather\n"
        "than discovering the split mid-task on an unrelated branch."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from-ref",
        default=None,
        help="Run the ratchet over the whole <ref>..HEAD range (CI twin) instead of staged files.",
    )
    parser.add_argument(
        "--report-debt",
        action="store_true",
        help="Measure package structure and list modules over a cap (advisory, always exits 0).",
    )
    # Tolerated, ignored: prek's commit-msg stage passes the message file path.
    parser.add_argument("ignored_commit_msg_file", nargs="?", default=None)
    args = parser.parse_args(argv)
    if args.report_debt:
        return run_debt_report()
    if args.from_ref is not None:
        return run_diff_mode(args.from_ref)
    return _run_staged()


if __name__ == "__main__":
    raise SystemExit(main())
