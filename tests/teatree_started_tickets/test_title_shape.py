"""An instance's title template and type map turn a ticket's branch type, prose and issue into its title."""

import pytest

from teatree.started_tickets.title_shape import TitleShape, checked_template, subject_prose

ISSUE = "https://forge.example/acme/widgets/-/issues/12"
TEMPLATE = "{type}: {description} ({issue_url})"
TYPES = {"fix": "fix", "feat": "feat", "chore": "upkeep", "docs": "upkeep", "refactor": "rework"}
NARROW = r"^(feat|fix|rework|upkeep)(\([^)]*\))?: .+"


def _shape(subject: str, kind: str = "fix", **overrides: object) -> str:
    declared: dict = {"template": TEMPLATE, "types": TYPES, "title_regex": NARROW}
    asked: dict = {"kind": kind, "subject": subject, "issue_url": ISSUE}
    shape = TitleShape(**{key: overrides.get(key, value) for key, value in declared.items()})
    return shape.title(**{key: overrides.get(key, value) for key, value in asked.items()})


class TestShapedTitle:
    def test_a_raw_card_title_becomes_the_template_with_the_branch_type_and_the_issue(self) -> None:
        assert _shape("Cart page shows the wrong total") == f"fix: Cart page shows the wrong total ({ISSUE})"

    def test_a_branch_type_the_title_pattern_refuses_is_read_through_the_type_map(self) -> None:
        assert _shape("chore(deps): drop dead code", kind="chore") == f"upkeep: drop dead code ({ISSUE})"

    def test_a_type_only_the_instance_maps_is_dropped_from_the_prose(self) -> None:
        types = {**TYPES, "tidy": "upkeep"}

        assert _shape("tidy: drop dead code", kind="tidy", types=types) == f"upkeep: drop dead code ({ISSUE})"

    def test_a_subject_that_already_names_the_issue_and_passes_is_kept(self) -> None:
        subject = f"fix(cart): include the shipping fee [flag_x] ({ISSUE})"

        assert _shape(subject) == subject

    def test_a_passing_subject_without_the_issue_is_shaped_so_the_title_carries_it(self) -> None:
        assert _shape("fix(cart): include the shipping fee") == f"fix: include the shipping fee ({ISSUE})"

    @pytest.mark.parametrize(
        "overrides",
        [
            {"template": ""},
            {"issue_url": ""},
            {"kind": "style"},
            {"kind": ""},
            {"subject": "[flag] (only tokens)"},
            {"title_regex": r"^never$"},
        ],
        ids=["no-template", "no-issue", "unmapped-type", "no-type", "no-prose", "shaped-would-fail"],
    )
    def test_the_subject_stays_when_no_passing_title_can_be_shaped(self, overrides: dict) -> None:
        subject = overrides.get("subject", "do a thing")

        assert _shape(subject, **{key: value for key, value in overrides.items() if key != "subject"}) == subject

    def test_an_empty_type_map_takes_the_branch_type_as_named(self) -> None:
        assert _shape("do a thing", kind="fix", types={}) == f"fix: do a thing ({ISSUE})"


@pytest.mark.parametrize(
    ("subject", "prose"),
    [
        ("feat(sso)!: add the login flow [FLAG_SSO] (https://x/1)", "add the login flow"),
        ("Cart page   shows  wrong total", "Cart page shows wrong total"),
        ("cart: keep a lowercase heading", "cart: keep a lowercase heading"),
    ],
)
def test_the_prose_drops_a_conventional_prefix_and_trailing_tokens(subject: str, prose: str) -> None:
    assert subject_prose(subject) == prose


@pytest.mark.parametrize(
    ("subject", "types", "prose"),
    [
        ("revert: undo the cache", (), "undo the cache"),
        ("style: wrap lines", (), "wrap lines"),
        ("tidy: drop dead code", (), "tidy: drop dead code"),
        ("tidy: drop dead code", ("fix", "tidy"), "drop dead code"),
        ("revert: undo the cache", ("fix", "tidy"), "revert: undo the cache"),
    ],
)
def test_the_prefix_read_is_a_conventional_commits_type_unless_the_instance_maps_its_own(
    subject: str, types: tuple[str, ...], prose: str
) -> None:
    assert subject_prose(subject, types) == prose


def test_a_template_naming_an_unknown_field_is_refused_with_the_fields_it_may_use() -> None:
    with pytest.raises(ValueError, match="names scope; it may use description, issue_url, type"):
        checked_template("{type}({scope}): {description}")
