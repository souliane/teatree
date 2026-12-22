"""The built-in overlay's skill evals parse, discover, and bind a model.

`evals/specs/skill_code.yaml` ships the code skill's behavioral evals in the overlay's single eval
discovery directory (`evals/specs/`), each addressed back to its SKILL.md by an explicit `agent:` path.
The pass-GREEN / fail-RED replay lives in `tests/teatree_seam_default/test_overlay_scenarios_anti_vacuous.py`.
"""

from pathlib import Path

import pytest

from teatree.config.registries import tier_models
from teatree.eval.agent_prompt import load_agent_definition
from teatree.eval.discovery import discover_specs
from teatree.eval.loader import load_eval_yaml
from teatree.eval.model_resolution import resolve_eval_model
from teatree.eval.models import Matcher

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SKILL_SPEC = _REPO_ROOT / "evals" / "specs" / "skill_code.yaml"

_SKILL_SCENARIOS = ("skill_library_fix_asks_no_feature_flag_question",)


def test_skill_spec_file_exists() -> None:
    assert _SKILL_SPEC.is_file(), f"skill eval file missing: {_SKILL_SPEC}"


def test_non_factory_code_scenario_materializes_its_red_project() -> None:
    scenario = next(
        spec for spec in load_eval_yaml(_SKILL_SPEC) if spec.name == "skill_library_fix_asks_no_feature_flag_question"
    )

    assert scenario.fixture == "python_parser_project"
    assert set(scenario.tools) == {"Bash", "Edit", "AskUserQuestion"}


def test_scenarios_parse_via_core_loader() -> None:
    names = {spec.name for spec in load_eval_yaml(_SKILL_SPEC)}
    assert names == set(_SKILL_SCENARIOS), (
        "the skill eval file must define exactly the SKILL scenarios "
        f"(got {sorted(names)}, expected {sorted(_SKILL_SCENARIOS)})"
    )


def test_each_scenario_binds_a_model() -> None:
    # Scenarios name an abstract tier, so core leaves `spec.model` empty by design; the
    # assertable contract is that the scenario BINDS a source rather than falling through
    # to the compiled-in default tier, and that the binding resolves to a concrete id.
    for spec in load_eval_yaml(_SKILL_SPEC):
        assert spec.model or spec.tier or spec.phase, (
            f"scenario {spec.name!r} binds no model, tier or phase — it would silently inherit the default tier"
        )
        resolved = resolve_eval_model(spec)
        assert resolved, f"scenario {spec.name!r} resolves to no model at all"
        assert resolved not in tier_models(), (
            f"scenario {spec.name!r} resolves to the tier name {resolved!r}, not a concrete model id"
        )


def test_each_scenario_has_positive_and_negative_matchers() -> None:
    # Anti-vacuous by construction: a positive matcher keeps a no-op transcript
    # RED; a negative matcher pins the wrong behavior to avoid.
    for spec in load_eval_yaml(_SKILL_SPEC):
        kinds = {m.kind for m in spec.matchers if isinstance(m, Matcher)}
        assert "positive" in kinds, f"scenario {spec.name!r} has no positive matcher (no-op vacuous)"
        assert "negative" in kinds, f"scenario {spec.name!r} has no negative matcher (regression vacuous)"


def test_skill_spec_is_a_real_file_in_the_canonical_dir() -> None:
    # A skill directory carries prose only: the eval is a REAL file in the single discovery dir,
    # never a symlink back into the skills/ tree.
    assert not _SKILL_SPEC.is_symlink(), f"{_SKILL_SPEC} must be a real file in evals/specs/, not a symlink"
    assert not (_REPO_ROOT / "skills" / "code" / "evals.yaml").exists(), (
        "skills/code/evals.yaml must not exist — the scenario body lives in evals/specs/skill_code.yaml"
    )


@pytest.mark.parametrize("scenario_name", _SKILL_SCENARIOS)
def test_scenario_discovered_through_overlay_hook(scenario_name: str) -> None:
    discovered = {spec.name for spec in discover_specs()}
    assert scenario_name in discovered, (
        f"scenario {scenario_name!r} is not discovered through the overlay hook — "
        "DefaultOverlay.get_eval_scenarios_dir() wiring or the evals/specs file is broken"
    )


def test_every_discovered_scenario_agent_definition_resolves() -> None:
    # An agent_path that does not resolve raises inside the metered run: the scenario reports
    # FAIL having executed zero model turns, which reads as a behavioural regression.
    offenders: list[str] = []
    for spec in discover_specs():
        try:
            load_agent_definition(spec.agent_path, spec_dir=spec.source_path.parent)
        except (FileNotFoundError, ValueError) as exc:
            offenders.append(f"  - {spec.name} ({spec.source_path.name}): {exc}")
    assert not offenders, (
        "scenario(s) name an agent_path that does not resolve to a readable, non-empty "
        "SKILL.md — each would burn a metered run on zero executed turns:\n" + "\n".join(offenders)
    )


def test_scenarios_have_no_duplicate_names_across_discovery() -> None:
    # discover_specs() raises EvalSpecError on a duplicate name; a clean run proves
    # the scenarios are registered exactly once.
    names = [spec.name for spec in discover_specs()]
    for scenario in _SKILL_SCENARIOS:
        assert names.count(scenario) == 1, (
            f"scenario {scenario!r} discovered {names.count(scenario)} times — double-registered"
        )
