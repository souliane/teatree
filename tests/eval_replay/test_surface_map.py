"""The surface map decides which recorded replay a changed behaviour path owes, and what nothing covers yet."""

from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.eval.changed_scenarios import MAX_SELECTIVE_PR_SCENARIOS
from teatree.eval.discovery import ScenarioCatalogError
from teatree.eval.loader import EvalSpecError
from teatree.eval.models import EvalSpec
from teatree.eval.surface_map import REPLAY_DIRECTORY, MapUnreadableError, SurfaceMap, findings, surface_selection
from teatree.quality.affected_tests import SurfaceSelection

_TRACKED = ["skills/alpha/SKILL.md", "src/teatree/eval/matchers.py", "docs/a.md"]


def _spec(tmp_path: Path, name: str, agent_path: str = "skills/alpha/SKILL.md", *, streams: bool = True) -> EvalSpec:
    scenarios = tmp_path / "scenarios"
    (scenarios / "fixtures").mkdir(parents=True, exist_ok=True)
    for kind in ("fail", "pass") if streams else ():
        (scenarios / "fixtures" / f"{name}_{kind}.stream.jsonl").write_text("{}\n", encoding="utf-8")
    return EvalSpec(
        name=name,
        scenario="s",
        agent_path=agent_path,
        prompt="p",
        matchers=(),
        source_path=scenarios / f"{name}.yaml",
    )


def _map(**overrides: object) -> SurfaceMap:
    fields = {"behaviour": ["skills/**/*.md"], "graders": ["src/teatree/eval/**/*.py"], "mapped": [], "uncovered": []}
    return SurfaceMap.model_validate(fields | overrides)


def _subjects(found: list[str]) -> list[str]:
    return [line.split(": ", 1)[0] for line in found]


def _selection(surface: SurfaceMap, changed: Sequence[str], specs: Sequence[EvalSpec]) -> SurfaceSelection:
    return surface.selection(changed, lambda: specs)


class TestReadingTheMap:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "behaviour: [unclosed",
            "behaviour: skills/**/*.md\ngraders: []\nmapped: []\nuncovered: []\n",
            "behaviour: []\ngraders: []\nmapped: []\n",
            "behaviour: []\ngraders: []\nmapped: []\nuncovered: []\nextra: 1\n",
        ],
        ids=["empty", "bad-yaml", "wrong-type", "missing-key", "unknown-key"],
    )
    def test_an_unreadable_map_is_refused(self, text: str) -> None:
        with pytest.raises(MapUnreadableError):
            SurfaceMap.parse(text)


class TestFindings:
    def test_a_scenario_grading_the_file_covers_it_without_an_entry(self, tmp_path: Path) -> None:
        assert findings(_map(), _TRACKED, [_spec(tmp_path, "alpha")]) == []

    def test_a_grader_path_is_covered_by_the_whole_directory_replay(self, tmp_path: Path) -> None:
        surface = _map(behaviour=["src/teatree/**/*judge*.py"])

        assert findings(surface, [*_TRACKED, "src/teatree/eval/judge.py"], [_spec(tmp_path, "alpha")]) == []

    @pytest.mark.parametrize(
        ("uncovered", "reason"),
        [
            ("skills/gone/SKILL.md", "not tracked"),
            ("docs/a.md", "outside every behaviour glob"),
            ("skills/alpha/SKILL.md", "already covered"),
        ],
    )
    def test_a_stale_uncovered_entry_is_named(self, tmp_path: Path, uncovered: str, reason: str) -> None:
        found = findings(_map(uncovered=[uncovered]), _TRACKED, [_spec(tmp_path, "alpha")])

        assert _subjects(found) == [uncovered]
        assert reason in found[0]

    def test_a_duplicate_uncovered_entry_is_named(self, tmp_path: Path) -> None:
        tracked = [*_TRACKED, "skills/new/SKILL.md"]

        found = findings(_map(uncovered=["skills/new/SKILL.md"] * 2), tracked, [_spec(tmp_path, "alpha")])

        assert _subjects(found) == ["skills/new/SKILL.md"]
        assert "listed twice" in found[0]

    @pytest.mark.parametrize(
        ("entry", "reason"),
        [
            ({"paths": ["skills/new/*.md"], "scenarios": ["ghost"]}, "unknown scenario"),
            ({"paths": ["skills/new/*.md"], "scenarios": ["bare"]}, "no recorded stream"),
            ({"paths": ["skills/new/*.md"], "replay_tests": ["tests/eval_replay/test_gone.py"]}, "not tracked"),
            ({"paths": ["skills/new/*.md"], "replay_tests": ["docs/a.md"]}, "outside tests/eval_replay"),
            ({"paths": ["skills/new/*.md"]}, "names no scenario and no replay test"),
            ({"paths": ["skills/never/*.md"], "scenarios": ["alpha"]}, "matches no tracked path"),
        ],
    )
    def test_a_broken_mapped_entry_is_named(self, tmp_path: Path, entry: dict, reason: str) -> None:
        specs = [_spec(tmp_path, "alpha"), _spec(tmp_path, "bare", "skills/bare/SKILL.md", streams=False)]

        found = findings(_map(mapped=[entry]), [*_TRACKED, "skills/new/SKILL.md"], specs)

        assert any(reason in line for line in found)

    @pytest.mark.parametrize("glob_field", ["behaviour", "graders"])
    def test_a_glob_matching_nothing_is_named(self, tmp_path: Path, glob_field: str) -> None:
        found = findings(_map(**{glob_field: ["nowhere/**/*.md"]}), _TRACKED, [_spec(tmp_path, "alpha")])

        assert "nowhere/**/*.md" in _subjects(found)

    def test_an_uncovered_list_that_shrinks_is_not_growth(self, tmp_path: Path) -> None:
        tracked = [*_TRACKED, "skills/a.md", "skills/b.md"]

        found = findings(
            _map(uncovered=["skills/a.md"]),
            tracked,
            [_spec(tmp_path, "alpha")],
            base=_map(uncovered=["skills/a.md", "skills/b.md"]),
        )

        assert not any("grew" in line for line in found)

    def test_paths_a_new_glob_brings_into_scope_are_not_growth(self, tmp_path: Path) -> None:
        tracked = [*_TRACKED, "agents/x.md", "agents/y.md"]
        head = _map(behaviour=["skills/**/*.md", "agents/*.md"], uncovered=["agents/x.md", "agents/y.md"])

        assert findings(head, tracked, [_spec(tmp_path, "alpha")], base=_map()) == []


class TestSelection:
    def test_a_changed_skill_selects_exactly_the_scenarios_that_grade_it(self, tmp_path: Path) -> None:
        specs = [_spec(tmp_path, "review"), _spec(tmp_path, "review_request", "skills/review-request/SKILL.md")]

        assert _selection(_map(), ["skills/alpha/SKILL.md"], specs) == SurfaceSelection(scenarios=("review",))

    def test_a_skill_graded_by_more_scenarios_than_the_pr_cap_selects_all_of_them(self, tmp_path: Path) -> None:
        names = [f"s{n:03d}" for n in range(MAX_SELECTIVE_PR_SCENARIOS + 1)]

        selection = _selection(_map(), ["skills/alpha/SKILL.md"], [_spec(tmp_path, name) for name in names])

        assert selection.scenarios == tuple(names)

    def test_a_quarantined_scenario_is_still_selected(self, tmp_path: Path) -> None:
        with patch("teatree.eval.changed_scenarios.suppressed_scenario_names", return_value=frozenset({"alpha"})):
            selection = _selection(_map(), ["skills/alpha/SKILL.md"], [_spec(tmp_path, "alpha")])

        assert selection.scenarios == ("alpha",)

    def test_a_mapped_entry_adds_its_scenarios_and_replay_tests(self, tmp_path: Path) -> None:
        entry = {
            "paths": ["src/teatree/agents/model_tiering.py"],
            "scenarios": ["alpha"],
            "replay_tests": ["tests/eval_replay/test_x.py"],
        }
        surface = _map(behaviour=["src/teatree/agents/*.py"], mapped=[entry])

        selection = _selection(surface, ["src/teatree/agents/model_tiering.py"], [_spec(tmp_path, "alpha")])

        assert selection == SurfaceSelection(keep=("tests/eval_replay/test_x.py",), scenarios=("alpha",))

    @pytest.mark.parametrize("behaviour", [["skills/**/*.md"], ["src/teatree/**/*judge*.py"]], ids=["grader", "both"])
    def test_a_grader_change_keeps_the_whole_replay_directory(self, tmp_path: Path, behaviour: list[str]) -> None:
        path = "src/teatree/eval/judge.py"

        selection = _selection(_map(behaviour=behaviour), [path], [_spec(tmp_path, "alpha")])

        assert selection == SurfaceSelection(keep=(REPLAY_DIRECTORY,))

    def test_a_change_confined_to_documents_selects_nothing_and_loads_no_scenario(self) -> None:
        def no_specs() -> Sequence[EvalSpec]:
            pytest.fail("the catalog was loaded for a change that touches no behaviour path")

        assert _map().selection(["docs/a.md", "evals/surface_map.yaml"], no_specs) == SurfaceSelection()

    def test_a_behaviour_path_with_no_entry_selects_the_full_lane_naming_it(self, tmp_path: Path) -> None:
        selection = _selection(_map(), ["skills/alpha/SKILL.md", "skills/new/SKILL.md"], [_spec(tmp_path, "alpha")])

        assert selection.full_reason.startswith("skills/new/SKILL.md has no surface-map entry")

    def test_a_path_on_the_uncovered_list_selects_the_full_lane(self, tmp_path: Path) -> None:
        surface = _map(uncovered=["skills/new/SKILL.md"])

        selection = _selection(surface, ["skills/new/SKILL.md"], [_spec(tmp_path, "alpha")])

        assert selection.full_reason.startswith("skills/new/SKILL.md is on the surface map's uncovered list")

    def test_a_path_graded_only_by_a_scenario_with_no_recorded_stream_selects_the_full_lane(
        self, tmp_path: Path
    ) -> None:
        selection = _selection(_map(), ["skills/alpha/SKILL.md"], [_spec(tmp_path, "bare", streams=False)])

        assert selection.full_reason.startswith("skills/alpha/SKILL.md maps only to scenarios with no recorded stream")


class TestSurfaceSelectionFromTheTree:
    @pytest.mark.parametrize("map_text", [None, "not: a map\n"], ids=["absent", "invalid"])
    def test_an_unreadable_map_selects_the_full_lane(self, tmp_path: Path, map_text: str | None) -> None:
        if map_text is not None:
            (tmp_path / "evals").mkdir()
            (tmp_path / "evals/surface_map.yaml").write_text(map_text, encoding="utf-8")

        assert "surface map" in surface_selection(tmp_path, ["docs/a.md"]).full_reason

    @pytest.mark.parametrize(
        "error", [EvalSpecError(Path("x.yaml"), 1, "bad"), ScenarioCatalogError("missing")], ids=["spec", "catalog"]
    )
    def test_a_catalog_that_does_not_load_selects_the_full_lane(self, tmp_path: Path, error: Exception) -> None:
        (tmp_path / "evals").mkdir()
        (tmp_path / "evals/surface_map.yaml").write_text(
            "behaviour: ['skills/**/*.md']\ngraders: []\nmapped: []\nuncovered: []\n", encoding="utf-8"
        )

        with patch("teatree.eval.surface_map.discover_core_specs", side_effect=error):
            selection = surface_selection(tmp_path, ["skills/alpha/SKILL.md"])

        assert "surface map" in selection.full_reason
