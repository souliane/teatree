"""The surface map: which recorded replay covers each behaviour path, and which paths nothing covers yet.

``evals/surface_map.yaml`` lists the behaviour globs, the grader globs (a change there keeps the whole replay
directory), the mapped entries the scenario YAML cannot derive, and the exact paths nothing covers. A path is covered
when the selector derives scenarios for it, a mapped entry names scenarios or replay tests for it, or it is a grader.
``surface_selection`` is the map as an input to the test selector: the replays a diff keeps, or FULL.
"""

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Self

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from teatree.eval.changed_scenarios import select_changed_scenarios
from teatree.eval.discovery import ScenarioCatalogError, discover_core_specs, fixture_dir_for
from teatree.eval.loader import EvalSpecError
from teatree.eval.models import EvalSpec
from teatree.quality.affected_tests import SurfaceSelection

MAP_RELATIVE_PATH = "evals/surface_map.yaml"
REPLAY_DIRECTORY = "tests/eval_replay"
STREAM_KINDS = ("fail", "pass", "noop")
EXIT_FINDINGS = 1
EXIT_UNREADABLE = 2


class MapUnreadableError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MappedEntry(_Strict):
    paths: tuple[str, ...]
    scenarios: tuple[str, ...] = ()
    replay_tests: tuple[str, ...] = ()


class SurfaceMap(_Strict):
    behaviour: tuple[str, ...]
    graders: tuple[str, ...]
    mapped: tuple[MappedEntry, ...]
    uncovered: tuple[str, ...]

    @classmethod
    def parse(cls, text: str) -> Self:
        try:
            return cls.model_validate(yaml.safe_load(text))
        except (yaml.YAMLError, ValidationError) as error:
            raise MapUnreadableError(error) from error

    @classmethod
    def load(cls, path: Path) -> Self:
        try:
            return cls.parse(path.read_text(encoding="utf-8"))
        except OSError as error:
            raise MapUnreadableError(error) from error

    def is_behaviour(self, path: str) -> bool:
        return _matches(path, self.behaviour)

    def is_grader(self, path: str) -> bool:
        return _matches(path, self.graders)

    def selection(self, changed: Iterable[str], specs: Callable[[], Sequence[EvalSpec]]) -> SurfaceSelection:
        paths = list(changed)
        keep = {REPLAY_DIRECTORY} if any(self.is_grader(path) for path in paths) else set()
        behaviour = [path for path in paths if self.is_behaviour(path) and not self.is_grader(path)]
        if not behaviour:
            return SurfaceSelection(keep=tuple(keep))
        loaded = specs()
        by_name = {spec.name: spec for spec in loaded}
        scenarios: set[str] = set()
        for path in behaviour:
            derived, tests = _targets(self, path, loaded)
            replayable = {name for name in derived if name in by_name and recorded_streams(by_name[name])}
            if not replayable and not tests:
                return SurfaceSelection(full_reason=f"{path} {self._no_replay(path, derived)} — FULL (fail-safe)")
            scenarios |= replayable
            keep |= tests
        return SurfaceSelection(keep=tuple(sorted(keep)), scenarios=tuple(sorted(scenarios)))

    def _no_replay(self, path: str, derived: Collection[str]) -> str:
        if path in self.uncovered:
            return "is on the surface map's uncovered list"
        if derived:
            return "maps only to scenarios with no recorded stream"
        return "has no surface-map entry"


def _matches(path: str, globs: Iterable[str]) -> bool:
    return any(PurePosixPath(path).full_match(glob) for glob in globs)


def recorded_streams(spec: EvalSpec) -> tuple[str, ...]:
    names = (f"{spec.name}_{kind}.stream.jsonl" for kind in STREAM_KINDS)
    return tuple(name for name in names if (fixture_dir_for(spec) / name).is_file())


def _targets(surface: SurfaceMap, path: str, specs: Sequence[EvalSpec]) -> tuple[frozenset[str], frozenset[str]]:
    selection = select_changed_scenarios([path], specs=specs, quarantined=())
    entries = [entry for entry in surface.mapped if _matches(path, entry.paths)]
    scenarios = (*selection.names, *selection.deferred_names, *(name for entry in entries for name in entry.scenarios))
    return frozenset(scenarios), frozenset(test for entry in entries for test in entry.replay_tests)


def _entry_findings(entry: MappedEntry, tracked: Collection[str], specs_by_name: Mapping[str, EvalSpec]) -> list[str]:
    label = ", ".join(entry.paths)
    found = [] if entry.scenarios or entry.replay_tests else [f"{label}: names no scenario and no replay test"]
    for name in entry.scenarios:
        if name not in specs_by_name:
            found.append(f"{label}: unknown scenario {name}")
        elif not recorded_streams(specs_by_name[name]):
            found.append(f"{label}: scenario {name} has no recorded stream")
    for test in entry.replay_tests:
        if not test.startswith(f"{REPLAY_DIRECTORY}/"):
            found.append(f"{label}: replay test {test} is outside {REPLAY_DIRECTORY}")
        elif test not in tracked:
            found.append(f"{label}: replay test {test} is not tracked")
    return found


def _uncovered_findings(
    surface: SurfaceMap, tracked: Collection[str], in_scope: Collection[str], covered: Collection[str]
) -> list[str]:
    found = []
    for path, count in sorted(Counter(surface.uncovered).items()):
        if path not in tracked:
            found.append(f"{path}: listed as uncovered but not tracked")
        elif path not in in_scope:
            found.append(f"{path}: listed as uncovered but outside every behaviour glob")
        elif path in covered:
            found.append(f"{path}: listed as uncovered but already covered")
        if count > 1:
            found.append(f"{path}: listed twice")
    return found


def findings(
    surface: SurfaceMap,
    tracked: Collection[str],
    specs: Sequence[EvalSpec],
    *,
    base: SurfaceMap | None = None,
) -> list[str]:
    specs_by_name = {spec.name: spec for spec in specs}
    globs = (*surface.behaviour, *surface.graders, *(glob for entry in surface.mapped for glob in entry.paths))
    found = [f"{glob}: matches no tracked path" for glob in globs if not any(_matches(p, [glob]) for p in tracked)]
    for entry in surface.mapped:
        found.extend(_entry_findings(entry, tracked, specs_by_name))

    in_scope = {path for path in tracked if surface.is_behaviour(path)}
    covered = {path for path in in_scope if surface.is_grader(path) or any(_targets(surface, path, specs))}
    found.extend(_uncovered_findings(surface, set(tracked), in_scope, covered))
    found.extend(
        f"{path}: behaviour path is neither covered by a scenario, mapped, a grader nor listed as uncovered"
        for path in sorted(in_scope - covered - set(surface.uncovered))
    )
    if base is not None and sum(base.is_behaviour(path) for path in surface.uncovered) > len(base.uncovered):
        found.append(f"uncovered: the list grew past the {len(base.uncovered)} entries of its base")
    return found


def surface_selection(root: Path, changed: Sequence[str]) -> SurfaceSelection:
    try:
        return SurfaceMap.load(root / MAP_RELATIVE_PATH).selection(changed, discover_core_specs)
    except (MapUnreadableError, EvalSpecError, ScenarioCatalogError) as error:
        return SurfaceSelection(full_reason=f"the surface map could not be applied ({error}) — FULL (fail-safe)")
