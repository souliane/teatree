r"""Select the eval scenarios a PR's changed files define (the selective-PR gate).

A metered behavioral-eval run is expensive (real ``claude`` SDK trials), so a PR
should run only the scenarios it actually touched — never the whole catalog. This
module is that selector: given the PR's changed file paths (one repo-relative
POSIX path per line, exactly what ``git diff --name-only`` emits), it discovers
every spec via :func:`discover_specs` and returns the ``name`` of each spec the
PR touched. A spec is touched two ways:

*   its ``source_path`` — the scenario YAML — is one of the changed paths. One
    YAML may define several scenarios, so editing it selects all of them.
*   its ``agent_path`` — the agent-facing skill file whose prose IS the graded
    system prompt — is one of the changed paths. Keying on the YAML alone
    meant editing the exact section a scenario grades selected ZERO scenarios, and
    the lane reported PASS having proven nothing about the subject matter that
    moved. When the caller supplies ``changed_sections`` (from
    :mod:`teatree.eval.changed_sections`), a spec declaring ``agent_sections`` is
    selected only if one of ITS sections changed, so editing an ungraded section of
    a shared skill file selects nothing extra; a spec with no ``agent_sections``
    grades the whole file and any edit selects it.

``source_path`` is absolute (``discover_specs`` globs an absolute catalog dir),
while the diff gives repo-relative paths; both are normalized to repo-relative
before comparing so the match is representation-independent. ``agent_path``
uses the same lookup order as the runner. Adding or removing a higher-priority
prompt also changes what the runner reads.

Changes to a declared available skill or its plugin metadata also select the scenarios that use that catalog.

The selective-PR lane runs the selected scenarios SEQUENTIALLY
in ONE job at a single trial, so the selection is capped at
:data:`MAX_SELECTIVE_PR_SCENARIOS`: a PR that mechanically touches every scenario
file (a ``model:``→``tier:`` backfill, a mass rename) would otherwise select the
whole ~210-scenario catalog and blow past the 80-min step cap — the cancellation
that reddened the eval job. Full coverage of a corpus-wide change is the
weekly sharded lane's job (it fans the catalog into
budget-safe shards via :mod:`teatree.eval.lane_shard`); the deferred tail is owed
to the nightly batch. The PR lane stays "bounded
by what changed" (BLUEPRINT §"Selective-PR eval") by capping at this ceiling.

A scenario listed in the known-red QUARANTINE (:mod:`teatree.eval.quarantine`) is
dropped from the selection after banding: section-scoping is precise, but
it makes a pre-existing behavioural failure a merge blocker for every unrelated
edit of the prose it grades. Suppression is SELECTION-scope only — a quarantined
scenario that runs still reds its run, and the weekly lane keeps grading it — and
the dropped names are surfaced on :attr:`ScenarioSelection.quarantined` so the
shrunken lane is visible in the CI log rather than silent.

The command over it is ``t3 eval changed-scenarios``.
"""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from teatree.eval.agent_prompt import (
    agent_path_inputs,
    catalog_input_directories,
    core_skill_catalog,
    scenario_skill_catalog_roots,
)
from teatree.eval.cli_stub_fixture import KNOWN_CLI_STUBS, local_stub_path
from teatree.eval.discovery import SCENARIOS_DIR, discover_specs
from teatree.eval.lane_shard import MAX_SCENARIOS_PER_SHARD
from teatree.eval.models import EvalSpec
from teatree.eval.quarantine import suppressed_scenario_names

REPO_ROOT = SCENARIOS_DIR.parents[1]

#: The most scenarios the single-job, single-trial selective-PR lane will run.
#: A clean_room scenario runs in seconds-to-a-minute, so this matches the weekly
#: lane's budget-safe per-shard ceiling (:data:`MAX_SCENARIOS_PER_SHARD`): a
#: sequential single-trial run of this many finishes well inside the 80-min step
#: cap. A diff that selects MORE than this (a corpus-wide mechanical edit) is
#: truncated to a deterministic sorted-name prefix; the deferred tail is owed to the
#: nightly owed batch, never silently dropped.
MAX_SELECTIVE_PR_SCENARIOS = MAX_SCENARIOS_PER_SHARD


@dataclass(frozen=True, slots=True)
class ScenarioSelection:
    """A capped selective-PR selection plus the truncation the cap applied.

    ``names`` is the bounded subset the lane runs; ``total_matched`` is how many the
    diff selected BEFORE the cap. When ``total_matched`` exceeds the cap the extra
    scenarios are deferred to the nightly owed batch — :meth:`truncation_note` renders
    the one-line signal so a corpus-wide PR's truncated coverage is visible in the CI
    log instead of hidden.

    ``quarantined`` is the disjoint set the diff matched but the known-red registry
    suppressed. It is kept OUT of ``total_matched`` because "suppressed" and
    "deferred to the nightly owed batch" are different claims, and rendered by
    :meth:`quarantine_note` so a suppression is visible in the same CI log rather than
    silently shrinking the lane.
    """

    names: list[str]
    total_matched: int
    cap: int
    quarantined: tuple[str, ...] = ()
    deferred_names: tuple[str, ...] = ()

    @property
    def truncated(self) -> bool:
        return self.total_matched > self.cap

    @property
    def deferred(self) -> int:
        return max(self.total_matched - len(self.names), 0)

    def truncation_note(self) -> str | None:
        if not self.truncated:
            return None
        return (
            f"coverage incomplete: {self.deferred} deferred; "
            f"selected {self.total_matched} changed scenarios, capped to {self.cap} for the "
            f"selective-PR lane; deferred {self.deferred} to the nightly owed batch"
        )

    def quarantine_note(self) -> str | None:
        if not self.quarantined:
            return None
        return (
            f"suppressed {len(self.quarantined)} quarantined known-red scenario(s) from this PR "
            f"lane — still graded and reported weekly, see evals/quarantine.yaml: "
            f"{', '.join(self.quarantined)}"
        )


#: Selection bands, sorted ahead of the name so the cap can never truncate away the
#: TIGHTEST evidence in favour of a broader match. ``PRECISE`` is "this diff
#: touched exactly what the scenario is built from" — its own YAML, or a section it
#: names. ``BROAD`` is "the scenario grades the whole file, or the granularity is
#: unknown", which any edit to the file satisfies.
_PRECISE = 0
_BROAD = 1


def _outer_checkout_root(repo_root: Path) -> Path:
    """The checkout enclosing *repo_root* — the fork root when core is vendored, else itself."""
    return next((p for p in (repo_root, *repo_root.parents) if (p / ".git").exists()), repo_root)


def _relative_to_root(path: Path, repo_root: Path) -> str:
    """The key a spec and a diff line must agree on, keyed to whichever checkout holds the path.

    An overlay ships its scenarios OUTSIDE the vendored core (``overlay/evals/specs/``) while
    ``repo_root`` is that core, so keying only against it fell through to the ABSOLUTE path —
    which no repo-relative diff line can equal. Every MR touching an overlay scenario therefore
    selected zero, and a lane that selects nothing reports success.
    """
    candidate = (path if path.is_absolute() else repo_root / path).resolve()
    try:
        return candidate.relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        outer = _outer_checkout_root(repo_root)  # walked only when the core root does not hold it
    try:
        return candidate.relative_to(outer.resolve()).as_posix()
    except ValueError:
        return candidate.as_posix()


def _source_or_stub_changed(spec: EvalSpec, wanted: set[str], repo_root: Path) -> bool:
    if _relative_to_root(spec.source_path, repo_root) in wanted:
        return True
    return any(
        _relative_to_root(local, repo_root) in wanted
        for name in spec.cli_stubs
        if name not in KNOWN_CLI_STUBS
        if (local := local_stub_path(name, spec.source_path, include_missing=True)) is not None
    )


def _catalog_changed(spec: EvalSpec, wanted: set[str], directories: set[str], repo_root: Path) -> bool:
    if not spec.available_skills:
        return False

    def present_or_changed(file: Path) -> bool:
        return file.is_file() or _relative_to_root(file, repo_root) in wanted

    roots = (core_skill_catalog(), *scenario_skill_catalog_roots(spec, is_file=present_or_changed))
    return any(
        _relative_to_root(directory, repo_root) in directories
        for root in roots
        for directory in catalog_input_directories(root, spec.available_skills)
    )


def _band(
    spec: EvalSpec,
    wanted: set[str],
    directories: set[str],
    changed_sections: Mapping[str, frozenset[str]],
    repo_root: Path,
) -> int | None:
    """The selection band for *spec*, or ``None`` when this diff does not select it."""
    if _source_or_stub_changed(spec, wanted, repo_root) or _catalog_changed(spec, wanted, directories, repo_root):
        return _PRECISE
    if not spec.agent_path:
        return None
    inputs = agent_path_inputs(spec.agent_path, spec.source_path.parent, working_dir=repo_root)
    if spec.fixture == "agent_skill_dir" and inputs[-1].is_file():
        directory = _relative_to_root(inputs[-1].parent, repo_root)
        if directory in directories:
            return _PRECISE
    band = None
    for path in inputs:
        key = _relative_to_root(path, repo_root)
        if key in wanted:
            touched = changed_sections.get(key)
            if not spec.agent_sections or touched is None:
                band = _BROAD
            elif touched.intersection(spec.agent_sections):
                return _PRECISE
    return band


def selection_for_changed(
    changed: Iterable[str],
    specs: Iterable[EvalSpec],
    repo_root: Path,
    *,
    changed_sections: Mapping[str, frozenset[str]] | None = None,
    quarantined: Collection[str] = (),
) -> ScenarioSelection:
    wanted = {_relative_to_root(Path(line.strip()), repo_root) for line in changed if line.strip()}
    directories = wanted | {parent.as_posix() for path in wanted for parent in Path(path).parents}
    sections = changed_sections or {}
    matched = {
        (band, spec.name)
        for spec in specs
        if (band := _band(spec, wanted, directories, sections, repo_root)) is not None
    }
    # Suppression happens AFTER banding and covers every band, so the _BROAD fail-safe
    # (a preamble-only or unreadable diff) cannot smuggle a tracked red back into the lane.
    suppressed = sorted({name for _, name in matched if name in quarantined})
    kept = sorted((band, name) for band, name in matched if name not in quarantined)
    # Cap to keep the single-job PR lane inside its step budget; band-then-name is
    # deterministic, so the same diff always selects the same bounded subset.
    return ScenarioSelection(
        names=[name for _, name in kept][:MAX_SELECTIVE_PR_SCENARIOS],
        deferred_names=tuple(name for _, name in kept[MAX_SELECTIVE_PR_SCENARIOS:]),
        total_matched=len(kept),
        cap=MAX_SELECTIVE_PR_SCENARIOS,
        quarantined=tuple(suppressed),
    )


def names_for_changed(
    changed: Iterable[str],
    specs: Iterable[EvalSpec],
    repo_root: Path,
    *,
    changed_sections: Mapping[str, frozenset[str]] | None = None,
    quarantined: Collection[str] = (),
) -> list[str]:
    return selection_for_changed(
        changed, specs, repo_root, changed_sections=changed_sections, quarantined=quarantined
    ).names


def specs_under(specs: Iterable[EvalSpec], scenarios_dir: Path) -> list[EvalSpec]:
    """The specs whose ``source_path`` lives under ``scenarios_dir`` — the per-consumer catalog filter.

    :func:`discover_specs` returns the whole union catalog (core plus every installed overlay's
    scenarios). A consuming repo owns only the scenarios under its OWN directory, so it passes that
    directory here: without the filter a PR touching a core scenario file would drag scenarios that
    are not the consumer's into the consumer's PR lane. Both sides are ``resolve()``-normalized so the
    match is representation-independent (the same discipline :func:`_relative_to_root` uses).
    """
    root = scenarios_dir.resolve()
    return [spec for spec in specs if spec.source_path.resolve().is_relative_to(root)]


def select_changed_scenarios(
    changed: Iterable[str],
    *,
    repo_root: Path = REPO_ROOT,
    specs: Iterable[EvalSpec] | None = None,
    changed_sections: Mapping[str, frozenset[str]] | None = None,
    quarantined: Collection[str] | None = None,
) -> ScenarioSelection:
    """The full selection (names + truncation) the selective-PR entry points surface.

    ``repo_root`` is what the diff paths are relative to; it defaults to teatree's own repo root.
    ``specs`` defaults to the whole union catalog (:func:`discover_specs`); a
    consuming overlay passes its own scenarios-dir-filtered subset (see :func:`specs_under`).
    ``changed_sections`` is the optional prose-granularity refinement from
    :func:`teatree.eval.changed_sections.changed_sections_by_path`; omitting it keeps the fail-safe
    whole-file reading of every changed ``agent_path``. ``quarantined`` defaults to the tracked
    known-reds in ``evals/quarantine.yaml`` (:mod:`teatree.eval.quarantine`) — pass an explicit
    collection to select against a different registry, or ``()`` to suppress nothing.
    """
    resolved_specs = discover_specs() if specs is None else specs
    resolved_quarantine = suppressed_scenario_names() if quarantined is None else quarantined
    return selection_for_changed(
        changed,
        resolved_specs,
        repo_root,
        changed_sections=changed_sections,
        quarantined=resolved_quarantine,
    )
