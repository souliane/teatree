"""The FINAL BDD source lives in one hidden comment; nothing about it is reader-visible."""

import json
import re

import pytest

from teatree.core.evidence import bdd_scenario_source as bdd

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_SOURCE: bdd.BddScenarioSource = {
    "scenario_page": "https://notion.so/example-prd",
    "scenario_revision": "2026-09-22",
    "status": "final",
    "scenario_ids": ["BDD-1", "BDD-2-002"],
}
_VISIBLE_BLOCK = """\
### Scenario source

- **Scenario page:** https://notion.so/example-prd
- **Scenario revision:** 2026-09-22
- **Scenario status:** final
- **Scenario IDs:** `BDD-1`, `BDD-2-002`
"""


def _plan(*parts: str) -> str:
    return "\n\n".join((*parts, "## Test Plan\n"))


def _declaration(body: str) -> str:
    return f"<!-- t3-bdd-source {body} -->"


def _refusal(body: str) -> bdd.BddSourceError:
    with pytest.raises(bdd.BddSourceError) as caught:
        bdd.validate_bdd_source(body)
    return caught.value


def test_rendered_declaration_is_invisible_and_round_trips() -> None:
    rendered = bdd.render_bdd_source(_SOURCE)

    assert _COMMENT.sub("", rendered).strip() == ""
    assert bdd.validate_bdd_source(_plan(rendered)) == _SOURCE


def test_visible_field_block_refuses_even_beside_a_hidden_declaration() -> None:
    error = _refusal(_plan(bdd.render_bdd_source(_SOURCE), _VISIBLE_BLOCK))

    assert error.kind == "bdd-source"
    assert "visible" in str(error)


def test_customer_prose_scenario_source_is_not_a_leak() -> None:
    prose = "### Scenario source\n\nThese scenarios follow the order page, cases 1 to 4.\n"

    bdd.refuse_visible_bdd_source(prose)


def test_field_lines_inside_a_comment_are_not_visible() -> None:
    hidden_block = f"<!--\n{_VISIBLE_BLOCK}-->"

    assert bdd.validate_bdd_source(_plan(bdd.render_bdd_source(_SOURCE), hidden_block)) == _SOURCE


def test_missing() -> None:
    error = _refusal(_plan())

    assert error.kind == "bdd-source"
    assert "missing" in str(error)
    assert "t3-bdd-source" in str(error)


def test_two_declarations() -> None:
    rendered = bdd.render_bdd_source(_SOURCE)

    error = _refusal(_plan(rendered, rendered))

    assert error.kind == "bdd-source"
    assert "exactly one" in str(error)


def test_preflight_names_status() -> None:
    error = _refusal(_plan(_declaration(json.dumps(_SOURCE | {"status": "preflight"}))))

    assert error.kind == "bdd-source"
    assert "preflight" in str(error)


@pytest.mark.parametrize(("body", "named"), [("{not json}", "not valid JSON"), ('["a"]', "JSON object")])
def test_malformed_declaration_json_fails_closed(body: str, named: str) -> None:
    error = _refusal(_plan(_declaration(body)))

    assert error.kind == "bdd-source"
    assert named in str(error)
    assert "missing" not in str(error)


@pytest.mark.parametrize("trace", ["BDD-1", '{"ids": ["BDD-1"]}', "[1]"])
def test_malformed_trace_fails_closed(trace: str) -> None:
    error = _refusal(_plan(bdd.render_bdd_source(_SOURCE), f"<!-- t3-bdd-trace {trace} -->"))

    assert error.kind == "bdd-trace"


def test_legacy_covers_single_segment_id_is_traced() -> None:
    error = _refusal(_plan(bdd.render_bdd_source(_SOURCE), "<!-- covers BDD-999 -->"))

    assert error.kind == "bdd-trace"
    assert "BDD-999" in str(error)


def test_coerce_keeps_invalid_stored_shape() -> None:
    preflight = _SOURCE | {"status": "preflight"}

    assert bdd.coerce_bdd_source(preflight) == preflight
    assert bdd.coerce_bdd_source({"status": "final"}) == {
        "scenario_page": "",
        "scenario_revision": "",
        "status": "final",
        "scenario_ids": [],
    }
    assert bdd.coerce_bdd_source(["not", "a", "mapping"]) is None


_TICKET_SOURCE: bdd.BddScenarioSource = {
    "kind": "ticket",
    "scenario_page": "https://example.test/org/repo/-/issues/4521",
    "scenario_revision": "abc123",
    "status": "final",
    "scenario_ids": ["TICKET-4521-001"],
}


def test_ticket_source_round_trips_with_its_kind() -> None:
    assert bdd.validate_bdd_source(_plan(bdd.render_bdd_source(_TICKET_SOURCE))) == _TICKET_SOURCE


def test_derived_ticket_source_names_one_id_per_scenario_and_at_least_one() -> None:
    three = bdd.ticket_scenario_source(issue_url="u", ticket_number="9", revision="r", scenario_count=3)
    none = bdd.ticket_scenario_source(issue_url="u", ticket_number="9", revision="r", scenario_count=0)

    assert three["scenario_ids"] == ["TICKET-9-001", "TICKET-9-002", "TICKET-9-003"]
    assert none["scenario_ids"] == ["TICKET-9-001"]
    assert three["kind"] == "ticket"


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("## BDD scenarios\n- a case", True),
        ("## 🧪 BDD scenarios\n", True),
        ("BDD\n===\nscenarios", True),
        ("Fix the overflow.\n\n## Acceptance\n- [ ] wraps", False),
        ("```\n# bdd notes\n```\n", False),
        ("", False),
    ],
)
def test_a_bdd_section_is_a_heading_of_the_work_item_description(description: str, *, expected: bool) -> None:
    assert bdd.has_bdd_section(description) is expected


@pytest.mark.parametrize(
    ("page", "ids"),
    [
        ("BDD-1-001 shows the name\nBDD-1-002 hides it\nBDD-1-001 again", ("BDD-1-001", "BDD-1-002")),
        ("a heading about /test-scenarios and a bdd-waiver line, BDD-based ideas, BDD-9", ()),
        ("```\nBDD-1-001\n```", ()),
        ("", ()),
    ],
    ids=["ids in order once", "words that only look like ids", "inside a fence", "empty"],
)
def test_scenario_ids_are_only_the_strict_ones_outside_code(page: str, ids: tuple[str, ...]) -> None:
    assert bdd.scenario_ids(page) == ids


def test_a_scenarios_page_counts_only_when_it_holds_ids() -> None:
    plain = "Fix the overflow.\n\n## Acceptance\n- [ ] wraps"

    assert bdd.has_bdd_section(plain, scenarios_page="## BDD scenarios\nsee https://notion.so/x") is False
    assert bdd.has_bdd_section(plain, scenarios_page="BDD-1-001 the screen shows the name") is True
    assert bdd.has_bdd_section("## BDD scenarios\n", scenarios_page="") is True
