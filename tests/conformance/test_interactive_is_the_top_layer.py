"""``interactive`` sits above the factory: it may load factory-side skills, never the reverse.

No other skill requires or names it, no agent definition declares it, no dispatched phase
bundle carries it, and no core code path names it as a skill. The plugin hooks under
``hooks/`` are the interactive layer itself and are deliberately outside this scan.
"""

import re
from pathlib import Path

import pytest

from teatree.agents.skill_bundle import resolve_skill_bundle
from teatree.skill_support.agent_declarations import agent_skill_declarations
from teatree.skill_support.index import build_skill_index
from teatree.skill_support.loading import _PHASE_TO_SKILL
from teatree.skill_support.requires_parser import parse_requires
from teatree.types import SkillMetadata
from tests.conformance._src_tree import python_files

_ROOT = Path(__file__).resolve().parents[2]
_SKILLS = _ROOT / "skills"
_TOP = _SKILLS / "interactive"

_NAMES_THE_TOP_SKILL = re.compile(
    r"t3:interactive\b|interactive/SKILL\.md|\.\./interactive/|\w*SKILL\w*\s*(?::\s*\w+\s*)?=\s*[\"'](?:t3:)?interactive[\"']"
)


def _is_top(name: str) -> bool:
    return name.removesuffix("/SKILL.md").rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1] == "interactive"


def _offending_lines(paths: list[Path]) -> list[str]:
    return [
        f"{path.relative_to(_ROOT)}:{number}: {line.strip()[:120]}"
        for path in paths
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if _NAMES_THE_TOP_SKILL.search(line)
    ]


def _other_skill_files() -> list[Path]:
    return [path for path in sorted(_SKILLS.rglob("*.md")) if _TOP not in path.parents]


@pytest.fixture(scope="module")
def skill_index() -> list[dict[str, object]]:
    return build_skill_index([_SKILLS])


def test_no_other_skill_requires_interactive() -> None:
    requiring = sorted(
        path.parent.name
        for path in _SKILLS.glob("*/SKILL.md")
        if path.parent != _TOP and any(_is_top(name) for name in parse_requires(path.read_text(encoding="utf-8")) or [])
    )
    assert not requiring, f"these skills require interactive, which only an attended session may load: {requiring}"


def test_no_other_skill_text_names_interactive() -> None:
    offenders = _offending_lines(_other_skill_files())
    assert not offenders, "a factory-side skill names interactive:\n" + "\n".join(offenders)


def test_no_agent_definition_declares_or_names_interactive() -> None:
    agents = sorted((_ROOT / "agents").glob("*.md"))
    declared = sorted(
        f"{path.name}: {name}"
        for path in agents
        for name in (*agent_skill_declarations(path).skills, *agent_skill_declarations(path).companion_skills)
        if _is_top(name)
    )
    assert agents
    assert not declared
    assert not _offending_lines(agents)


@pytest.mark.parametrize("phase", sorted(_PHASE_TO_SKILL))
def test_no_dispatched_phase_bundle_carries_interactive(phase: str, skill_index: list[dict[str, object]]) -> None:
    bundle = resolve_skill_bundle(
        phase=phase,
        overlay_skill_metadata=SkillMetadata(),
        skill_index=skill_index,
        detection_root=_ROOT,
        stage_skills=[],
    )
    assert bundle
    assert not [name for name in bundle if _is_top(name)]


def test_no_core_code_names_interactive_as_a_skill() -> None:
    offenders = _offending_lines(python_files(_ROOT / "src" / "teatree"))
    assert not offenders, "core code names the interactive skill:\n" + "\n".join(offenders)


@pytest.mark.parametrize(
    "line",
    [
        "Load `/t3:interactive` first.",
        "see [`../interactive/SKILL.md`](../interactive/SKILL.md)",
        'ATTENDED_SESSION_SKILL = "interactive"',
        "PLATFORM_SKILL: str = 't3:interactive'",
    ],
)
def test_the_scan_recognises_every_way_of_naming_the_skill(line: str) -> None:
    assert _NAMES_THE_TOP_SKILL.search(line)


@pytest.mark.parametrize(
    "line",
    [
        'lane in {"loop", "headless", "interactive"}',
        'INTERACTIVE = "interactive"',
        'MODE -->|"interactive"| CONTRIB',
    ],
)
def test_the_scan_leaves_lane_and_mode_names_alone(line: str) -> None:
    assert not _NAMES_THE_TOP_SKILL.search(line)


def test_the_top_skill_exists_and_requires_the_factory_side_skills() -> None:
    assert _is_top("t3:interactive")
    assert _is_top("skills/interactive/SKILL.md")
    assert parse_requires((_TOP / "SKILL.md").read_text(encoding="utf-8")) == ["rules", "coordinating"]
