"""What happens to dormant code is written once; every surface that plans, codes, debugs or reviews links it."""

import pytest

from teatree.quality.catalog import load_catalog
from tests.conformance._one_home import files_carrying, flat
from tests.conformance._src_tree import REPO_ROOT

HOME = "skills/rules/references/asking-questions.md"
SECTION = "Nothing Stays Dormant Silently"
LINK = f'`{HOME}` § "{SECTION}"'

#: Sentences only the home may carry; a second copy anywhere else is a defect.
HOME_WORDING = (
    "uses what already records that call",
    "plans them as left as is until answered",
    "becomes one line beside the switch that keeps it off",
)

#: The registries and the scanner the home routes to; each must still be named there.
EXISTING_RECORDS = (
    "teatree.config.gate_evidence",
    "teatree.loop.scanners.inert_gate_questions",
    "teatree.config.feature_flags.FEATURE_FLAGS",
    "teatree.loops.seed_inertness",
)

ROUTED_SURFACES = (
    "skills/architecture-design/SKILL.md",
    "agents/planner.md",
    "skills/code/SKILL.md",
    "skills/debug/SKILL.md",
    "skills/review/SKILL.md",
    "agents/reviewer.md",
    "skills/architectural-review/SKILL.md",
)

_ARCHITECTURAL_REVIEW_CARVE_OUT = "A dormant unit takes neither path (§ 2)."


def _section() -> str:
    return (REPO_ROOT / HOME).read_text(encoding="utf-8").split(f"## {SECTION}", 1)[1].split("\n## ", 1)[0]


def test_the_home_carries_the_section_and_its_wording() -> None:
    assert all(sentence in flat(_section()) for sentence in HOME_WORDING)


def test_the_home_routes_to_the_existing_records() -> None:
    assert [record for record in EXISTING_RECORDS if f"`{record}`" not in _section()] == []


def test_the_wording_has_one_home() -> None:
    assert files_carrying(HOME_WORDING) == {HOME}


@pytest.mark.parametrize("surface", ROUTED_SURFACES)
def test_each_surface_links_the_home_instead_of_restating_it(surface: str) -> None:
    text = (REPO_ROOT / surface).read_text(encoding="utf-8")
    assert LINK in text
    assert not any(sentence in flat(text) for sentence in HOME_WORDING)


def test_the_home_names_every_routed_surface() -> None:
    assert [surface for surface in ROUTED_SURFACES if f"`{surface}`" not in _section()] == []


def test_the_periodic_review_neither_implements_nor_files_a_dormant_unit() -> None:
    assert _ARCHITECTURAL_REVIEW_CARVE_OUT in (REPO_ROOT / "skills/architectural-review/SKILL.md").read_text(
        encoding="utf-8"
    )


def test_the_shipped_inert_entry_puts_a_dormant_thing_to_the_owner() -> None:
    entry = next(entry for entry in load_catalog() if entry.id == "shipped-inert")
    assert f'{HOME} § "{SECTION}"' in " ".join(entry.preferred_pattern.split())
