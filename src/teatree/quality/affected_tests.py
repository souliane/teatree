"""Select tests for local changes and merge requests.

Tach follows imports. The force-keep plugin also retains changed tests, their
fixtures, source mirrors, cross-cutting suites, scenario replays and tests that
read changed files or directories. Both names of a renamed file contribute.
A helper imported by a test can supply the file or directory it reads.

The local lane runs the full suite when its selection machinery changes or when
it cannot scope a change. Merge requests select affected tests from both commits.
The sharded main run validates the whole tree and its coverage.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from teatree.quality.changed_set import (
    ChangedSet,
    ChangedSetError,
    ChangeEntry,
    FullTrigger,
    changed_paths,
    classify,
    committed_changes,
    is_migration,
)
from teatree.quality.doc_impact import disk_reference_reader_lookup, is_doc_path, reference_tokens
from teatree.quality.mutation_plugins import doctest_collectable, doctest_ignore
from teatree.quality.page_files import page_file_tests
from teatree.quality.test_path_mirror import expected_test_dir

#: The tach pytest plugin's default base — our escalation diff pins the same ref, so the
#: force-keep layer and the plugin agree on which commits count as "changed".
DEFAULT_BASE = "origin/main"

#: The dotted import path pytest loads the force-keep layer from (``-p <this>``).
FORCE_KEEP_PLUGIN = "teatree.quality.force_keep_plugin"
SURFACE_KEEP_OPTION = "--teatree-surface-keep"
SURFACE_SCENARIO_OPTION = "--teatree-surface-scenario"
#: The pytest marker a scenario replay item carries, ``eval_scenario("<name>")``.
SCENARIO_MARKER = "eval_scenario"

#: Cross-cutting, subprocess-heavy suites an import graph cannot fully model — force-keep
#: them on EVERY scoped selection so their blind spot is a constant cost, not a skip.
FLOOR_DIRS: tuple[str, ...] = ("tests/quality", "tests/integration", "tests/conformance")

#: These readers scan Python source instead of importing it, so Tach cannot infer their inputs.
#: Keep them for source changes without adding an overlay pod to empty or docs-only diffs.
SOURCE_INVENTORY_TESTS: tuple[str, ...] = (
    "tests/scripts/test_untrusted_text_producers.py",
    "tests/scripts/test_cards_never_park_started_work.py",
)

#: The lane's own selection machinery. A diff that edits any of these changes WHICH tests
#: this lane picks, so the lane cannot be trusted to validate its own change: the verdict
#: is FULL before any other classification runs. Membership is by exact path — the test
#: ``test_every_pinned_path_exists_on_disk`` fails on a stale entry, so a rename cannot
#: silently drop a file out of the fail-safe. Everything reachable only THROUGH these (the tach
#: plugin, ``pyproject.toml``'s pytest config, ``conftest.py``) already forces FULL by its
#: own trigger, and CI's whole-tree sharded lane is the backstop for all of it.
SELECTION_DEFINING_PATHS: frozenset[str] = frozenset(
    {
        "src/teatree/quality/affected_tests.py",  # this module: the escalation policy
        "src/teatree/quality/changed_set.py",  # the shared changed-set + FULL-trigger classifier
        "src/teatree/quality/disk_reader_imports.py",
        "src/teatree/quality/doc_impact.py",  # the non-imported-path partition + reference map
        "src/teatree/quality/page_files.py",  # which package's tests render a page file
        "src/teatree/quality/force_keep_plugin.py",  # applies force-keep over tach's deselection
        "src/teatree/quality/test_path_mirror.py",  # the mirror + test-file resolvers both consume
        "src/teatree/cli/affected_tests_tools.py",  # emits the pytest invocation
        "dev/test-affected.sh",
        "scripts/ci/assign_shards.py",
        "scripts/ci/core-shard.sh",
        "evals/surface_map.yaml",  # the map the selector reads
        "scripts/eval/check_surface_map.py",  # the check that holds the map to the tree
        "src/teatree/eval/surface_map.py",  # the reader that turns the map into a selection
        "src/teatree/eval/changed_scenarios.py",  # derives the scenario links the map relies on
    }
)

#: ``dev/`` holds lane runners — shell / compose / Dockerfile assets nothing imports and
#: the local suite never executes. Their impact is mapped by reference (like docs), not
#: escalated. A ``.py`` under ``dev/`` is excluded: python IS importable, so it falls
#: through to the shared classifier's out-of-root FULL.
_LANE_RUNNER_PREFIX = "dev/"

#: Trees the plugin maps no module for: the pipeline definition, and the scripts and hooks tests load by file name.
OUTSIDE_TACH_PREFIXES: tuple[str, ...] = ("ci/", "scripts/", "hooks/")
OUTSIDE_TACH_PATHS: frozenset[str] = frozenset({".gitlab-ci.yml"})
_PYTHON_SUFFIXES: tuple[str, ...] = (".py", ".pyi")

#: VCS / editor / build-context config nothing imports and the local suite never executes
#: — the same shape as a doc or a ``dev/`` lane runner, so the only test
#: that can observe an edit is one whose source NAMES it. An ALLOWLIST by exact path, never
#: a rule: anything unlisted keeps the shared classifier's fail-safe FULL, so ``uv.lock``
#: (a dependency change), ``pyproject.toml`` (the pytest config) and ``.pre-commit-config.yaml``
#: still escalate. Without this, one ``.gitignore`` edit ran the whole suite locally.
NON_EXECUTABLE_CONFIG_PATHS: frozenset[str] = frozenset({".gitignore", ".editorconfig", ".dockerignore"})

#: The browser suite is a lane of its own: of the core suite, only the tests that name one of its files read it.
_BROWSER_SUITE_PREFIX = "e2e/"
_SRC_MODULE_PREFIX = "src/teatree/"
SOURCE_ROOT = "src"
SOURCE_DOCTEST_ARGS = (SOURCE_ROOT, doctest_ignore(SOURCE_ROOT))
_SRC_PREFIX = f"{SOURCE_ROOT}/"
_TESTS_PREFIX = "tests/"
_TESTS_CONFIG_PREFIX = "tests/config/"
_EVAL_DATA_SUFFIXES = (".yaml", ".jsonl", ".md")
EVAL_HARNESS_PATHS: tuple[str, ...] = (
    "tests/eval_harness",
    "tests/eval_replay",
    "tests/teatree_eval",
    "tests/teatree_cli/eval",
    "tests/teatree_cli/test_eval.py",
)


@dataclass(frozen=True)
class SurfaceSelection:
    """What ``evals/surface_map.yaml`` asks of a diff: FULL with a reason, or the replays to keep."""

    full_reason: str = ""
    keep: tuple[str, ...] = ()
    scenarios: tuple[str, ...] = ()


SurfaceReader = Callable[[tuple[str, ...]], SurfaceSelection]


@dataclass(frozen=True)
class SelectionVerdict:
    full: bool
    reason: str
    create_db: bool
    surface: SurfaceSelection = SurfaceSelection()
    scoped_src: tuple[Path, ...] = ()
    scoped_tests: tuple[Path, ...] = ()
    #: Changed paths nothing imports (docs + ``dev/`` lane runners) — mapped to the tests
    #: whose source NAMES them rather than escalated to the whole tree.
    scoped_reference_mapped: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectionReason:
    test: str
    kind: str  # floor | reference-read | mirror | self-changed
    chain: tuple[str, ...]


@dataclass(frozen=True)
class ForceKeep:
    """The escalation set force-kept over the tach plugin's deselection (SCOPED only)."""

    paths: tuple[str, ...] = ()
    reasons: tuple[SelectionReason, ...] = ()
    warnings: tuple[str, ...] = ()
    scenarios: tuple[str, ...] = ()

    def keeps(self, rel_path: str, scenario: str | None) -> bool:
        """A selected scenario's item is kept anywhere; another's only by a keep that is not a mere reference-read."""
        if scenario in self.scenarios:
            return True
        covering = [kept for kept in self.paths if rel_path == kept or rel_path.startswith(f"{kept}/")]
        if scenario is None:
            return bool(covering)
        read_only = {reason.test for reason in self.reasons if reason.kind == "reference-read"}
        return any(kept not in read_only for kept in covering)


@dataclass(frozen=True)
class Selection:
    full: bool
    reason: str
    create_db: bool = False
    base_ref: str = DEFAULT_BASE
    head_ref: str | None = None
    force_keep: tuple[str, ...] = ()
    doctest_targets: tuple[str, ...] = ()
    reasons: tuple[SelectionReason, ...] = ()
    changed_src: tuple[str, ...] = ()
    changed_tests: tuple[str, ...] = ()
    changed_reference_mapped: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    scenarios: tuple[str, ...] = ()
    surface_keep: tuple[str, ...] = ()

    def pytest_args(self, *, test_db_cloned: bool = False) -> list[str]:
        """Positional pytest args for this selection.

        A FULL verdict carries ``--teatree-selected-full`` so the runner can distinguish
        it from an empty selector response and run the whole suite with the plugin OFF.
        A SCOPED verdict activates the tach plugin (``--tach --tach-base <base>``)
        and loads the force-keep layer (``-p teatree.quality.force_keep_plugin``); the
        two run in ONE session. Changed src modules keep CI's ``--doctest-modules``
        parity — passing them (and an explicit ``tests`` root, so the positionals do not
        clobber ``testpaths``) as collection roots.

        ``create_db`` normally emits ``--create-db``; when the caller has refreshed the
        test DB via the opt-in template clone, pass
        ``test_db_cloned=True`` so the same drift instead emits ``--reuse-db``.
        """
        db = (["--reuse-db"] if test_db_cloned else ["--create-db"]) if self.create_db else []
        if self.full:
            return [*db, "--teatree-selected-full"]
        if self.doctest_targets:
            return [*db, *self.scoped_flags(), _TESTS_PREFIX.rstrip("/"), *self.doctest_targets, "--doctest-modules"]
        return [*db, *self.scoped_flags()]

    def scoped_flags(self) -> list[str]:
        """The tach plugin with its base and head, and the force-keep layer, without a root or a database flag."""
        return [
            "--tach",
            "--tach-base",
            self.base_ref,
            *(("--tach-head", self.head_ref) if self.head_ref else ()),
            "-p",
            FORCE_KEEP_PLUGIN,
            *(f"{SURFACE_KEEP_OPTION}={path}" for path in self.surface_keep),
            *(f"{SURFACE_SCENARIO_OPTION}={name}" for name in self.scenarios),
        ]

    def report(self) -> str:
        if self.full:
            return f"affected-tests: FULL — {self.reason}"
        return (
            f"affected-tests: SCOPED (tach plugin + force-keep) — {len(self.force_keep)} force-kept path(s), "
            f"{len(self.doctest_targets)} changed src module(s), "
            f"{len(self.changed_reference_mapped)} changed non-imported path(s), "
            f"{len(self.scenarios)} mapped replay scenario(s)"
        )

    def explain(self, test: str | None = None) -> list[str]:
        chosen = [reason for reason in self.reasons if test is None or reason.test == test]
        if test is not None and not chosen:
            return [f"{test}: not force-kept by this diff (tach selects it only if a changed module reaches it)"]
        return [f"{reason.test} [{reason.kind}]: " + " -> ".join(reason.chain) for reason in chosen]


def module_of(path: str) -> str | None:
    """Map ``src/teatree/foo/bar.py`` → ``teatree.foo.bar`` (``__init__`` → the package)."""
    if not (path.startswith(_SRC_MODULE_PREFIX) and path.endswith(".py")):
        return None
    dotted = path[len(_SRC_PREFIX) : -len(".py")].replace("/", ".")
    return dotted.removesuffix(".__init__")


def is_lane_runner(path: str) -> bool:
    """True when *path* is a ``dev/`` lane runner — nothing imports it, no test executes it.

    Excludes python (importable ⇒ the shared classifier's out-of-root FULL owns it) and
    the selection-defining ``dev/test-affected.sh``, which forces FULL before any
    reference mapping is reached.
    """
    if path in SELECTION_DEFINING_PATHS or path.endswith(_PYTHON_SUFFIXES):
        return False
    return path.startswith(_LANE_RUNNER_PREFIX)


def is_reference_mapped(path: str) -> bool:
    """True when *path* has no import-graph edges, so its impact is mapped textually.

     Docs, ``dev/`` lane runners, the browser suite, a package's page files and :data:`NON_EXECUTABLE_CONFIG_PATHS`:
    the only test that can observe a change to one is a test whose source NAMES
     it, so ``build_force_keep`` maps it to those readers instead of escalating the whole
     tree.
    """
    return (
        is_doc_path(path)
        or is_lane_runner(path)
        or path in NON_EXECUTABLE_CONFIG_PATHS
        or path in OUTSIDE_TACH_PATHS
        or path.startswith((*OUTSIDE_TACH_PREFIXES, _BROWSER_SUITE_PREFIX))
        or page_file_tests(path) is not None
        or (path.startswith("evals/") and path.endswith(_EVAL_DATA_SUFFIXES))
    )


def _extra_full_trigger(path: str) -> str | None:
    """FULL triggers beyond the shared changed-set classifier.

    ``changed_set.classify`` scopes a changed ``tests/**/*.py`` to itself (correct for
    the push gate's doctest/ast-grep sweep). Three of those change test SEMANTICS
    suite-wide, so for test SELECTION they must instead force FULL.
    """
    name = Path(path).name
    if name == "factories.py":
        return "factories.py changes shared fixtures suite-wide"
    if path.startswith(_TESTS_CONFIG_PREFIX):
        return "tests/config settings affect the whole suite"
    if path.startswith(_TESTS_PREFIX) and name.startswith("django_settings"):
        return "django settings affect the whole suite"
    return None


def classify_selection(changed: ChangedSet, *, surface: SurfaceSelection) -> SelectionVerdict:
    return _classify_selection(_with_rename_sources(changed), surface=surface)


def _with_rename_sources(changed: ChangedSet) -> ChangedSet:
    removed = tuple(
        ChangeEntry(status="D", path=entry.old_path)
        for entry in changed.entries
        if entry.status.startswith("R") and entry.old_path
    )
    return ChangedSet(entries=(*changed.entries, *removed), base_ref=changed.base_ref)


def _classify_selection(changed: ChangedSet, *, surface: SurfaceSelection) -> SelectionVerdict:
    """Route a diff to FULL or the scoped src+test+reference lists, reusing the shared classifier.

    The lane's own selection machinery is checked FIRST: a diff touching
    :data:`SELECTION_DEFINING_PATHS` is FULL unconditionally, because a selection cannot
    validate a change to the code that computes it; the surface map's own FULL verdict is checked next.

    Non-imported paths — docs and ``dev/`` lane runners — are partitioned
    out next so they never reach the shared classifier's out-of-root escalation; their
    impact is mapped to the tests that NAME them instead. Everything else keeps the
    escalations on top of :func:`teatree.quality.changed_set.classify`: factories/settings
    force FULL, a migration additionally requires ``--create-db``, and any remaining path
    the shared classifier merely IGNORED still becomes FULL.
    """
    create_db = any(is_migration(path) for path in changed.paths)
    selection_defining = sorted(path for path in changed.paths if path in SELECTION_DEFINING_PATHS)
    if selection_defining:
        return SelectionVerdict(
            full=True,
            reason=(
                f"the lane's own test-selection machinery changed ({selection_defining[0]}) — "
                "a selection cannot validate its own change"
            ),
            create_db=create_db,
        )
    if surface.full_reason:
        return SelectionVerdict(full=True, reason=surface.full_reason, create_db=create_db)

    reference_mapped = tuple(sorted({entry.path for entry in changed.entries if is_reference_mapped(entry.path)}))
    executable = ChangedSet(
        entries=tuple(entry for entry in changed.entries if not is_reference_mapped(entry.path)),
        base_ref=changed.base_ref,
    )
    base: FullTrigger = classify(executable)
    if base.full:
        return SelectionVerdict(full=True, reason=base.reason, create_db=create_db)

    for entry in executable.entries:
        extra = _extra_full_trigger(entry.path)
        if extra:
            return SelectionVerdict(full=True, reason=f"{extra} ({entry.path})", create_db=create_db)

    scoped = {str(p) for p in base.scoped_src} | {str(p) for p in base.scoped_tests}
    ignored = [path for path in executable.paths if path not in scoped]
    if ignored:
        return SelectionVerdict(
            full=True,
            reason=f"non-code/out-of-root file a data-driven or doc test may read ({ignored[0]}) — FULL (fail-safe)",
            create_db=create_db,
        )
    return SelectionVerdict(
        full=False,
        reason=base.reason,
        create_db=create_db,
        scoped_src=base.scoped_src,
        scoped_tests=base.scoped_tests,
        scoped_reference_mapped=reference_mapped,
        surface=surface,
    )


def merge_request_verdict(changed: ChangedSet, *, surface: SurfaceSelection) -> SelectionVerdict:
    """The verdict of a merge request's run, which is never FULL: main runs every test once.

    A FULL trigger keeps what it probably affects. Python under the two roots goes to tach by its module, deleted
    or not; every other path goes to the tests that name it; a conftest keeps its folder; a behaviour path the
    surface map does not cover keeps every replay.
    """
    changed = _with_rename_sources(changed)
    verdict = _classify_selection(changed, surface=surface)
    if not verdict.full:
        return verdict
    paths = set(changed.paths)
    python = [path for path in paths if path.endswith(_PYTHON_SUFFIXES)]
    src = {path for path in python if path.startswith(_SRC_MODULE_PREFIX)}
    tests = {path for path in python if path.startswith(_TESTS_PREFIX)}
    replays = ("tests/eval_replay",) if surface.full_reason else ()
    return SelectionVerdict(
        full=False,
        reason=f"merge request: affected tests only, main runs every test ({verdict.reason})",
        create_db=verdict.create_db,
        surface=SurfaceSelection(keep=(*surface.keep, *replays), scenarios=surface.scenarios),
        scoped_src=tuple(Path(path) for path in sorted(src)),
        scoped_tests=tuple(Path(path) for path in sorted(tests)),
        scoped_reference_mapped=tuple(sorted(paths - src - tests)),
    )


def verdict_for(changed: ChangedSet, *, surface: SurfaceSelection, head_ref: str | None) -> SelectionVerdict:
    """Two named commits are a merge request's run; the working tree is the local lane, which keeps FULL."""
    if head_ref:
        return merge_request_verdict(changed, surface=surface)
    return classify_selection(changed, surface=surface)


def _under_floor(path: str, floor_dirs: tuple[str, ...]) -> bool:
    return any(path == floor or path.startswith(f"{floor}/") for floor in floor_dirs)


def disk_mirror_lookup(root: Path) -> Callable[[str], str | None]:
    """A mirror resolver: module → its ``tests/teatree_<pkg>/.../test_<leaf>.py`` if it exists."""

    def lookup(module: str) -> str | None:
        expected = expected_test_dir(module, root)
        if expected is None:
            return None
        leaf = module.rsplit(".", 1)[-1]
        candidate = f"{expected.path}/test_{leaf}.py"
        return candidate if (root / candidate).is_file() else None

    return lookup


class _ForceKept:
    """Accumulates path → reason, first pass wins, never listing a floor-dir test twice."""

    def __init__(self, floor_dirs: tuple[str, ...]) -> None:
        self._floor_dirs = floor_dirs
        self.reasons: dict[str, SelectionReason] = {}

    def add(self, path: str, kind: str, chain: tuple[str, ...]) -> bool:
        if path in self.reasons or _under_floor(path, self._floor_dirs):
            return False
        self.reasons[path] = SelectionReason(test=path, kind=kind, chain=chain)
        return True

    def add_changed_test(self, path: Path) -> None:
        self.add(str(path), "self-changed", (f"{path} (changed test)",))
        if path.name == "conftest.py" and path.parent != Path("tests"):
            self.add(path.parent.as_posix(), "conftest", (f"{path} sets up every test of its folder",))

    def add_page_file_tests(self, paths: tuple[str, ...]) -> None:
        for path in paths:
            if tests := page_file_tests(path):
                self.add(tests, "page-file", (f"{path} is rendered by its package's tests",))


def _keep_eval_replays(kept: _ForceKept, verdict: SelectionVerdict) -> None:
    if any(path.startswith("evals/") for path in verdict.scoped_reference_mapped):
        for harness_path in EVAL_HARNESS_PATHS:
            kept.add(harness_path, "eval-harness", ("eval data changed — exercise the eval harness",))
    for surface_path in verdict.surface.keep:
        kept.add(surface_path, "surface-map", ("evals/surface_map.yaml maps a changed behaviour path to it",))


def build_force_keep(
    root: Path,
    verdict: SelectionVerdict,
    *,
    floor_dirs: tuple[str, ...] = FLOOR_DIRS,
    reference_reader_lookup: Callable[[frozenset[str]], tuple[str, ...]] | None = None,
    mirror_lookup: Callable[[str], str | None] | None = None,
) -> ForceKeep:
    """The escalation set force-kept over the tach plugin, computed from *verdict*.

    A FULL verdict never runs the plugin, so its force-keep is irrelevant → empty. A
    SCOPED verdict force-keeps the floor dirs (always), the changed test files, the tests
    that name a changed file or scan its directory, and the
    mirror test of each changed src module (belt-and-braces: the plugin's import walk
    should already reach it). The disk resolvers are injected so the pure assembly is
    testable without disk.
    """
    if verdict.full:
        return ForceKeep()

    reader_lookup = (
        reference_reader_lookup if reference_reader_lookup is not None else disk_reference_reader_lookup(root)
    )
    mirror = mirror_lookup if mirror_lookup is not None else disk_mirror_lookup(root)

    kept = _ForceKept(floor_dirs)
    warnings: list[str] = []

    for floor in floor_dirs:
        kept.reasons[floor] = SelectionReason(test=floor, kind="floor", chain=(f"{floor} always runs (cross-cutting)",))

    if any(str(path).endswith(".py") for path in verdict.scoped_src):
        for inventory in SOURCE_INVENTORY_TESTS:
            kept.add(inventory, "source-inventory", ("reads Python source under src/teatree",))

    for path in verdict.scoped_tests:
        kept.add_changed_test(path)

    _keep_eval_replays(kept, verdict)
    kept.add_page_file_tests(verdict.scoped_reference_mapped)

    for module in (module_of(str(p)) for p in verdict.scoped_src):
        if module is None:
            continue
        mirror_path = mirror(module)
        if mirror_path and kept.add(mirror_path, "mirror", (f"mirror path of {module}",)):
            warnings.append(f"mirror {mirror_path} for {module} force-kept over tach — belt-and-braces")

    for reader in reader_lookup(
        reference_tokens((*verdict.scoped_reference_mapped, *verdict.scoped_src, *verdict.scoped_tests))
    ):
        kept.add(reader, "reference-read", (f"{reader} names a changed file or directory",))

    ordered = sorted(kept.reasons)
    return ForceKeep(
        paths=tuple(ordered),
        reasons=tuple(kept.reasons[path] for path in ordered),
        warnings=tuple(warnings),
        scenarios=verdict.surface.scenarios,
    )


def read_changes(root: Path, base_ref: str, head_ref: str | None) -> ChangedSet:
    """The working tree against *base_ref*, or two commits when *head_ref* names one, as tach's ``--tach-head`` does."""
    if head_ref:
        return committed_changes(base_ref, head_ref, cwd=root)
    return changed_paths(base_ref=base_ref, cwd=root)


def build_selection(
    root: Path, base_ref: str = DEFAULT_BASE, *, head_ref: str | None = None, read_surface: SurfaceReader
) -> Selection:
    """Wire the impure edge (git diff) around the escalation policy — NO tach subprocess.

    Fail-safe: a dirty/shallow merge-base degrades to a whole-tree FULL run with the
    plugin OFF — a selector that cannot prove its scope must run everything, never
    skip-as-pass. On a scoped verdict the tach plugin does the reverse-import graph walk
    in-session; this returns only the escalation force-keep layer over it.
    """
    try:
        changed = read_changes(root, base_ref, head_ref)
    except ChangedSetError as exc:
        return Selection(full=True, reason=f"could not compute the changed set ({exc}) — FULL (fail-safe)")

    verdict = verdict_for(changed, surface=read_surface(changed.paths), head_ref=head_ref)
    if verdict.full:
        return Selection(full=True, reason=verdict.reason, create_db=verdict.create_db, base_ref=base_ref)

    force_keep = build_force_keep(root, verdict)
    changed_src = tuple(str(p) for p in verdict.scoped_src)
    return Selection(
        full=False,
        reason=verdict.reason or "scoped to the diff — no FULL trigger",
        create_db=verdict.create_db,
        base_ref=base_ref,
        head_ref=head_ref,
        force_keep=force_keep.paths,
        doctest_targets=doctest_collectable(changed_src, SOURCE_ROOT),
        reasons=force_keep.reasons,
        changed_src=changed_src,
        changed_tests=tuple(str(p) for p in verdict.scoped_tests),
        changed_reference_mapped=verdict.scoped_reference_mapped,
        warnings=force_keep.warnings,
        scenarios=force_keep.scenarios,
        surface_keep=verdict.surface.keep,
    )
