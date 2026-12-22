import pytest

from teatree.quality.docs_map import MAP_PATH
from teatree.quality.docs_scope import check_refresh_scope, selection_from_batch, writable_refresh_page

PAGE = "docs/mechanism.md"
BODY = "# Mechanism\n\n<!-- BEGIN GENERATED: toolchain -->\nPython.\n<!-- END GENERATED: toolchain -->\n"
MAP = '[[page]]\npath="docs/mechanism.md"\ncovers=["src/**"]\nreviewed_at="unreviewed"\n'


@pytest.mark.parametrize(
    ("path", "writable"),
    [
        ("docs/blueprint/lifecycle-fsm.md", True),
        ("docs/mechanism.md", True),
        ("docs/BLUEPRINT.md", False),
        ("README.md", False),
        ("AGENTS.md", False),
        ("skills/rules/SKILL.md", False),
        ("docs/generated/agent-roster.md", False),
        ("docs/docs-map.toml", False),
        ("docs/../BLUEPRINT.md", False),
        ("/docs/page.md", False),
    ],
)
def test_one_writable_page_policy_matches_the_write_contract(path: str, *, writable: bool) -> None:
    assert writable_refresh_page(path) is writable


def test_refresh_accepts_only_the_selected_page_and_stamp() -> None:
    before = {PAGE: BODY, MAP_PATH: MAP}
    after = {PAGE: BODY + "\nA checked claim.\n", MAP_PATH: MAP.replace("unreviewed", "a" * 40)}
    assert check_refresh_scope(before, after, [PAGE], reviewed_base="a" * 40) == []


@pytest.mark.parametrize(
    "path",
    ["docs/other.md", "skills/rules/SKILL.md", "RULES.md", "docs/generated/toolchain.md"],
)
def test_refresh_refuses_another_file(path: str) -> None:
    assert check_refresh_scope({path: "old"}, {path: "new"}, [PAGE])


@pytest.mark.parametrize("body", [BODY.replace("Python.", "Wrong."), BODY + "<!-- BEGIN GENERATED: other -->\n"])
def test_refresh_refuses_generated_edits_and_new_unpaired_markers(body: str) -> None:
    assert check_refresh_scope({PAGE: BODY}, {PAGE: body}, [PAGE])


def test_refresh_refuses_map_configuration_changes() -> None:
    assert check_refresh_scope({MAP_PATH: MAP}, {MAP_PATH: MAP.replace("src/**", "other/**")}, [PAGE])


def test_refresh_refuses_deleting_or_adding_a_page() -> None:
    assert check_refresh_scope({PAGE: BODY}, {}, [PAGE])
    assert check_refresh_scope({}, {PAGE: BODY}, [PAGE])


def test_refresh_requires_a_valid_selection() -> None:
    assert check_refresh_scope({}, {}, [])
    assert check_refresh_scope({}, {}, ["../outside.md"])


def test_refresh_stamp_cannot_claim_another_base() -> None:
    assert check_refresh_scope(
        {MAP_PATH: MAP}, {MAP_PATH: MAP.replace("unreviewed", "b" * 40)}, [PAGE], reviewed_base="a" * 40
    )


@pytest.mark.parametrize(
    "batch",
    [
        None,
        {},
        {"version": 2},
        {"version": 1, "main_sha": "invalid", "pages": []},
        {"version": True, "main_sha": "a" * 40, "pages": [{"path": PAGE, "map_entry": {"path": PAGE}}]},
        {"version": 1.0, "main_sha": "a" * 40, "pages": [{"path": PAGE, "map_entry": {"path": PAGE}}]},
    ],
)
def test_missing_or_malformed_batch_is_rejected(batch: object) -> None:
    with pytest.raises(ValueError, match="refresh"):
        selection_from_batch(batch)


def test_batch_selection_is_recovered_without_a_signal() -> None:
    batch = {"version": 1, "main_sha": "a" * 40, "pages": [{"path": PAGE, "map_entry": {"path": PAGE}}]}
    assert selection_from_batch(batch) == ((PAGE,), "a" * 40)


@pytest.mark.parametrize(
    "pages",
    [
        [],
        [None],
        [{"path": "../outside.md"}],
        [{"path": PAGE}],
        [{"path": PAGE, "map_entry": {"path": "docs/other.md"}}],
    ],
)
def test_invalid_page_records_cannot_enter_a_batch(pages: object) -> None:
    with pytest.raises((ValueError, TypeError), match="refresh"):
        selection_from_batch({"version": 1, "main_sha": "a" * 40, "pages": pages})


def test_duplicate_page_and_unselected_stamp_are_rejected() -> None:
    record = {"path": PAGE, "map_entry": {"path": PAGE}}
    with pytest.raises(ValueError, match="duplicate"):
        selection_from_batch({"version": 1, "main_sha": "a" * 40, "pages": [record, record]})
    other = MAP + '\n[[page]]\npath="docs/other.md"\nreviewed_at="unreviewed"\n'
    assert check_refresh_scope(
        {MAP_PATH: other}, {MAP_PATH: other.replace('path="docs/other.md"', 'path="docs/else.md"')}, [PAGE]
    )
    assert check_refresh_scope({PAGE: BODY}, {PAGE: BODY}, [PAGE]) == []
