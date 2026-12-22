"""A refusal that says only the owner can pass it also names the route a recorded owner grant passes it by."""

from pathlib import Path

from tests._refusal_scan_kit import marker_refusals_without_the_grant_route, refusal_strings

ROOT = Path(__file__).resolve().parents[2]
SOURCE_TREES = [
    ROOT / "src" / "teatree",
    ROOT / "hooks",
]


def test_every_refusal_string_that_names_the_owner_as_the_only_way_through_names_the_grant_route() -> None:
    findings = marker_refusals_without_the_grant_route(SOURCE_TREES)

    assert [f"{finding.path}:{finding.line}: {finding.text[:80]}" for finding in findings] == []


def test_the_scan_finds_a_refusal_that_leaves_the_grant_route_out() -> None:
    source = (
        "def check(card):\n"
        "    if card.owner_only:\n"
        '        raise PermissionError("this row is owner-only")\n'
        '    message = "only the owner can approve this"\n'
        "    return message\n"
    )

    found = [refusal.text for refusal in refusal_strings(source) if "owner" in refusal.text]

    assert found == ["this row is owner-only", "only the owner can approve this"]


def test_the_scan_leaves_a_prompt_that_is_not_a_refusal_alone() -> None:
    source = 'PROMPT = "never ask the owner for a fact you can read"\n'

    assert refusal_strings(source) == []


def test_a_standing_grant_is_not_the_recorded_owner_grant_route(tmp_path: Path) -> None:
    (tmp_path / "refusal.py").write_text(
        'message = "only the owner can pass this, and the standing grant does not cover it"\n'
    )

    findings = marker_refusals_without_the_grant_route([tmp_path])

    assert [finding.text for finding in findings] == [
        "only the owner can pass this, and the standing grant does not cover it"
    ]
