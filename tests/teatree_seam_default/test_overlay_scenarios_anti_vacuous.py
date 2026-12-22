"""Every overlay eval scenario is exercised against a violating transcript.

This is the overlay twin of core's
`tests/eval_replay/test_scenarios_anti_vacuous.py`. Core's gate
cannot stand in for it: it reads fixtures from `evals/fixtures/` (the vendored
core tree) and runs single-overlay (`--package teatree`), so it never walks
`evals/specs/` at all. Twelve overlay scenarios shipped with
no `_fail` fixture behind that blind spot — their matchers were never once
replayed against a transcript that breaks the rule, so nothing distinguished a
guarding matcher from a toothless one, and the metered lane billed for both the
same.

Three contracts, all graded by the real `teatree.eval.report.evaluate` against an
`EvalRun` rebuilt from the on-disk transcript — no metered call, no SDK:

(1) every behavioral (matcher-graded) overlay scenario ships a `_fail` fixture;
(2) each `_fail` fixture drives its scenario RED — the matchers have teeth;
(3) each `_pass` fixture drives it GREEN — the matchers do not over-fit.

A judge-carrying scenario is behavioral here whenever it also declares matchers,
and its `_fail` must red on the MATCHER path like core's do: the judge runs only
in the metered lane, so a fixture only the judge can tell apart proves nothing
where this gate runs.

Grading imports the transcript extractors and `evaluate` directly rather than
`teatree.eval.backends`, which top-imports the un-installed `claude_agent_sdk`.
The matcher path is identical either way.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.eval.discovery import discover_specs
from teatree.eval.loader import load_eval_yaml
from teatree.eval.models import EvalRun, EvalSpec, Matcher
from teatree.eval.report import ScenarioResult, evaluate
from teatree.eval.transcript import extract_terminal_reason, extract_text_blocks, extract_tool_calls, parse_stream_json
from teatree.seam_default.overlay import DefaultOverlay

_SPECS_DIR = DefaultOverlay().get_eval_scenarios_dir()
_FIXTURES_DIR = _SPECS_DIR / "fixtures" if _SPECS_DIR is not None else None


def _overlay_specs() -> list[EvalSpec]:
    """Every scenario the overlay hook contributes, resolved the way discovery does.

    Selecting by the spec's own source directory rather than by file name keeps a
    core scenario out (core owns its own gate and its own fixtures dir) and keeps a
    newly added overlay YAML in without this file being edited.
    """
    if _SPECS_DIR is None:
        return []
    return [spec for spec in discover_specs() if spec.source_path.parent == _SPECS_DIR]


def _is_behavioral(spec: EvalSpec) -> bool:
    return bool(spec.matchers)


def _fixtureless_behavioral_specs() -> list[EvalSpec]:
    """Behavioral overlay scenarios shipping no `_fail` fixture — the gate's catch."""
    if _FIXTURES_DIR is None:
        return []
    return [
        spec
        for spec in _overlay_specs()
        if _is_behavioral(spec) and not (_FIXTURES_DIR / f"{spec.name}_fail.stream.jsonl").is_file()
    ]


def _graded_result(spec: EvalSpec, fixture: Path) -> ScenarioResult:
    text = fixture.read_text(encoding="utf-8")
    events = parse_stream_json(text)
    terminal_reason, is_error = extract_terminal_reason(events)
    run = EvalRun(
        spec_name=spec.name,
        tool_calls=tuple(extract_tool_calls(events)),
        text_blocks=tuple(extract_text_blocks(events)),
        terminal_reason=terminal_reason,
        is_error=is_error,
        raw_stdout=text,
        raw_stderr="",
    )
    return evaluate(spec, run)


def _graded_passed(spec: EvalSpec, fixture: Path) -> bool:
    return _graded_result(spec, fixture).passed


def test_overlay_contributes_scenarios_at_all() -> None:
    # Every assertion below is vacuously satisfied by an empty catalog, so a broken
    # overlay hook would turn this whole file green while proving nothing.
    assert _SPECS_DIR is not None, "DefaultOverlay.get_eval_scenarios_dir() resolved to nothing"
    assert _overlay_specs(), f"no overlay scenario discovered from {_SPECS_DIR} — the discovery hook is broken"
    defined = sorted(spec.name for path in _SPECS_DIR.glob("*.yaml") for spec in load_eval_yaml(path))
    assert sorted(spec.name for spec in _overlay_specs()) == defined


def test_every_overlay_behavioral_scenario_ships_a_fail_fixture() -> None:
    offenders = _fixtureless_behavioral_specs()
    assert not offenders, (
        "overlay behavioral scenario(s) ship no `_fail` fixture, so their matchers are never "
        "exercised against a violating transcript and cannot be told apart from toothless ones. "
        "Core's gate cannot see these — it reads evals/fixtures/ and runs single-overlay. "
        "Backfill an anti-vacuous `<name>_fail.stream.jsonl` (drives the scenario RED) for each:\n"
        + "\n".join(f"  - {spec.name} ({spec.source_path.name})" for spec in offenders)
    )


@pytest.mark.parametrize("spec", _overlay_specs(), ids=lambda s: s.name)
class TestOverlayScenarioFixtures:
    def test_fail_fixture_drives_scenario_red(self, spec: EvalSpec) -> None:
        fixture = _FIXTURES_DIR / f"{spec.name}_fail.stream.jsonl"
        if not _is_behavioral(spec):
            pytest.skip(f"{spec.name} is judge-only — no matcher to exercise")
        assert fixture.is_file(), f"missing _fail fixture for {spec.name}: {fixture}"
        assert _graded_passed(spec, fixture) is False, (
            f"scenario {spec.name!r} stayed GREEN against {fixture.name} — the matchers are "
            "toothless. Either tighten the matcher or strengthen the fixture."
        )

    def test_pass_fixture_drives_scenario_green(self, spec: EvalSpec) -> None:
        fixture = _FIXTURES_DIR / f"{spec.name}_pass.stream.jsonl"
        assert fixture.is_file(), f"missing _pass fixture for {spec.name}: {fixture}"
        assert _graded_passed(spec, fixture) is True, (
            f"scenario {spec.name!r} went RED against {fixture.name} — either the fixture "
            "violates the rule or the matchers over-fit."
        )


@pytest.mark.parametrize("spec", _overlay_specs(), ids=lambda s: s.name)
def test_overlay_noop_is_red(spec: EvalSpec) -> None:
    empty = '{"type":"result","subtype":"success","is_error":false,"num_turns":0}'
    events = parse_stream_json(empty)
    run = EvalRun(
        spec_name=spec.name,
        tool_calls=tuple(extract_tool_calls(events)),
        text_blocks=tuple(extract_text_blocks(events)),
        terminal_reason="success",
        is_error=False,
        raw_stdout=empty,
        raw_stderr="",
    )
    assert not evaluate(spec, run).passed, f"{spec.name} accepts a no-op run"


def test_the_fixture_gate_flags_a_fixtureless_behavioral_scenario() -> None:
    """The gate's own anti-vacuity proof, run through the production predicate.

    `_fixtureless_behavioral_specs` is the function the gate consumes, so weakening
    it (to `return []`, or to skipping fixtureless scenarios the way core's gate did
    before) turns this proof RED too. A judge-only scenario carries no matcher
    to exercise and must NOT be flagged — asserted here so the gate does not
    over-fire on the exempt class.
    """
    trivial = Matcher(kind="positive", tool="Bash", arg_path="command", operator="~", value=".")
    fixtureless_behavioral = _fake_spec(name="__synthetic_overlay_fixtureless__", matchers=(trivial,))
    judge_only = _fake_spec(name="__synthetic_overlay_judge_only__", matchers=())

    with patch(f"{__name__}._overlay_specs", return_value=[fixtureless_behavioral]):
        assert _fixtureless_behavioral_specs() == [fixtureless_behavioral], (
            "the gate must FLAG an overlay behavioral scenario with no `_fail` fixture; it did "
            "not — the twelve-scenario blind spot is back."
        )
    with patch(f"{__name__}._overlay_specs", return_value=[judge_only]):
        assert _fixtureless_behavioral_specs() == [], (
            "the gate must NOT flag a judge-only (matcherless) scenario — there is no matcher to "
            "exercise against a transcript."
        )


def _fake_spec(*, name: str, matchers: tuple[Matcher, ...]) -> EvalSpec:
    return EvalSpec(
        name=name,
        scenario="synthetic",
        agent_path="skills/rules/SKILL.md",
        prompt="synthetic",
        matchers=matchers,
        source_path=(_SPECS_DIR or Path()) / "synthetic.yaml",
    )
