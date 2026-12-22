"""How a card names a ticket: its own title first, then its merge request's, then the request and its repository."""

import pytest

from teatree.core.modelkit.ticket_card_title import (
    TITLE_KEYS,
    neutral_link_label,
    safe_ticket_card_title,
    shown_ticket_title,
)

_A = "https://x.test/r/-/merge_requests/1"
_B = "https://x.test/r/-/merge_requests/2"


def test_cut_title_retries_the_safe_short_text_when_the_full_title_is_unsafe() -> None:
    short = "Readable short title..."

    assert (
        safe_ticket_card_title(short, {"issue_title": "Readable short title unsafe_dash_live"}, "this ticket") == short
    )


def test_complete_eighty_character_short_title_wins_over_unrelated_full_title() -> None:
    short = "Readable " * 8 + "Precise!"
    assert len(short) == 80
    assert safe_ticket_card_title(short, {"issue_title": "Another valid title"}, "this ticket") == short


def test_seed_cut_on_a_space_uses_the_full_title() -> None:
    full = "The owner card should show the whole issue title when the seed stops on a space between words here"
    short = full[:80]
    assert short.endswith(" ")

    assert safe_ticket_card_title(short, {"issue_title": full}, "this ticket") == full


def test_whole_short_prefix_wins_over_the_longer_issue_title() -> None:
    assert (
        safe_ticket_card_title(
            "Fix the login page", {"issue_title": "Fix the login page crash on Safari"}, "this ticket"
        )
        == "Fix the login page"
    )


def test_unrelated_ellipsis_short_wins_over_the_imported_title() -> None:
    assert (
        safe_ticket_card_title("Investigate the hang...", {"issue_title": "Old imported title"}, "this ticket")
        == "Investigate the hang..."
    )


def test_eighty_character_seed_ends_at_a_word_boundary_with_no_ellipsis_without_its_issue_title() -> None:
    short = "Improve the owner decision card so its description, selected answer and result stay clear"[:80]
    assert short.endswith("result s")

    for extra in ({"issue_title": "Short dreaming ledger title"}, {}):
        assert safe_ticket_card_title(short, extra, "this ticket") == (
            "Improve the owner decision card so its description, selected answer and result"
        )


@pytest.mark.parametrize(
    ("extra", "url", "expected"),
    [
        pytest.param(
            {"prs": {"https://github.com/example/widgets/pull/3": {"title": "Count the widgets (#3)"}}},
            "https://github.com/example/widgets/issues/2",
            "Count the widgets",
            id="another-recorded-request-without-its-trailing-reference",
        ),
        pytest.param(
            {"mr_title_generated": "Show the widget totals"}, "", "Show the widget totals", id="the-generated-title"
        ),
        pytest.param({"prs": {"": {"title": "unsafe_name"}}}, "", "this ticket", id="nothing-readable-keeps-fallback"),
    ],
)
def test_an_untitled_ticket_falls_back_to_its_recorded_merge_request_title(
    extra: dict[str, object], url: str, expected: str
) -> None:
    assert safe_ticket_card_title("", extra, "this ticket", url=url) == expected


@pytest.mark.parametrize(
    ("short", "extra", "expected"),
    [
        pytest.param(
            "",
            {
                "issue_title": "Old imported issue title",
                "prs": {"https://x.test/r/-/merge_requests/4": {"title": "Count"}},
            },
            "Count",
            id="the-merge-request-title-before-the-issue-title",
        ),
        pytest.param(
            "", {"issue_title": "Old imported issue title"}, "Old imported issue title", id="no-request-the-issue-title"
        ),
        pytest.param(
            "Count the widgets (https://gitlab.com/example-group/example-product/-/work_items/4)",
            {},
            "Count the widgets",
            id="a-seeded-title-without-its-trailing-link",
        ),
    ],
)
def test_the_own_title_then_the_merge_request_title_then_the_issue_title(
    short: str, extra: dict[str, object], expected: str
) -> None:
    assert safe_ticket_card_title(short, extra, "this ticket") == expected


@pytest.mark.parametrize(
    ("recorded", "read", "expected"),
    [
        pytest.param({_A: "Title A", _B: "Title B"}, ["Forge B"], "Title B", id="recorded-for-this-request-first"),
        pytest.param({_A: "Title A"}, ["Forge B"], "Forge B", id="read-for-this-request-before-another"),
        pytest.param({_A: "Title A"}, [], "Title A", id="another-request-before-the-issue"),
    ],
)
def test_the_request_the_title_names_comes_before_any_other(
    recorded: dict[str, str], read: list[str], expected: str
) -> None:
    extra = {"issue_title": "Old imported issue title", "prs": {url: {"title": t} for url, t in recorded.items()}}

    assert safe_ticket_card_title("", extra, "this ticket", url=_B, merge_request_titles=read) == expected


@pytest.mark.parametrize(
    ("url", "label"),
    [
        (
            "https://gitlab.com/example-group/example-product/-/merge_requests/351",
            "merge request 351 of example-product",
        ),
        ("https://github.com/example/widgets/pull/61", "pull request 61 of widgets"),
        ("https://gitlab.com/example-group/example-product/-/work_items/9", "an issue of example-product"),
        ("dogfood-smoke://run/2", "untitled work"),
    ],
)
def test_the_neutral_label_names_the_request_and_its_repository(url: str, label: str) -> None:
    assert neutral_link_label(url) == label


def test_whole_eighty_character_title_matching_its_issue_title_is_kept() -> None:
    title = "Make the owner cards readable for someone who never saw the factory before today"
    assert len(title) == 80

    assert safe_ticket_card_title(title, {"issue_title": title}, "this ticket") == title


def test_a_title_reads_the_same_from_the_title_keys_alone() -> None:
    url = "https://github.com/acme/shop/pull/7"
    everything = {
        "prs": {url: {"title": "Vouchers work on discounted products"}},
        "issue_title": "Vouchers",
        "mr_title_generated": "Vouchers",
        "notes": "x" * 100,
    }
    needed = {key: everything[key] for key in TITLE_KEYS}

    for short_description in ("", "Vouchers..."):
        assert shown_ticket_title(short_description, needed, url=url) == shown_ticket_title(
            short_description, everything, url=url
        )
