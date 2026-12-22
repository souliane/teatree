"""The `issue_url` shape classifier behind the silent-freeze probe."""

import subprocess
import sys

import pytest
from django.test import TestCase

from teatree.core.forge_url import (
    LoopAnchorScheme,
    directive_impl_anchor,
    is_cadence_anchor_url,
    is_forge_url,
    is_loop_anchor_url,
    is_loop_row_url,
    is_synthetic_ticket_url,
    loop_anchor_description,
    loop_anchor_q,
    umbrella_row,
)
from teatree.core.models import Ticket
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL, slack_conversation_anchor


@pytest.mark.parametrize(
    "url",
    ["https://github.com/souliane/teatree/issues/3274", "http://gitlab.example.com/acme/app/-/issues/7"],
)
def test_forge_urls_are_real_and_not_synthetic(url: str) -> None:
    assert is_forge_url(url)
    assert not is_synthetic_ticket_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "architectural-review://t3-teatree",
        "eval-local://t3-teatree",
        "scanning-news://t3-teatree",
        "dogfood-smoke://t3-teatree",
        "3274",
    ],
)
def test_cadence_anchors_and_bare_numbers_are_synthetic(url: str) -> None:
    assert is_synthetic_ticket_url(url)
    assert not is_forge_url(url)


@pytest.mark.parametrize("url", ["", "auto:feat/some-branch"])
def test_local_anchors_are_deliverable_work_not_synthetic(url: str) -> None:
    # Excluding these would trade the false positive for a false negative:
    # a branch-anchored ticket carries real work with no forge issue behind it.
    assert not is_synthetic_ticket_url(url)
    assert not is_forge_url(url)


_UMBRELLA = SYNTHETIC_LOOP_UMBRELLA_URL
_HIDDEN_ANCHORS = {
    "backlog-sweep://t3-teatree": "Loop anchor: backlog sweep (t3-teatree)",
    "dogfood-smoke://t3-teatree": "Loop anchor: dogfood smoke (t3-teatree)",
    "triage-assessor://t3-teatree": "Loop anchor: triage assessor (t3-teatree)",
    "weekly-post://weekly-feature-digest:2026-W48": "Loop anchor: weekly post (weekly-feature-digest:2026-W48)",
    "status-page://acme": "Loop anchor: status page (acme)",
    "3274": "Loop anchor: stray ticket number",
    _UMBRELLA: "Loop anchor: umbrella",
    f"{_UMBRELLA}#directive=5": "Loop anchor: directive 5",
    f"{_UMBRELLA}#owner-ask=7": "Loop anchor: owner ask 7",
    f"{_UMBRELLA}#slack=standing/coordinating/t3-teatree/@factory/conversation": "Loop anchor: conversation",
    slack_conversation_anchor(channel="C1", slack_ts="1.2"): "Loop anchor: conversation",
    f"{_UMBRELLA}#conversation=a/b/conversation": "Loop anchor: conversation",
}
_WORK_CARRYING_ROWS = {
    "docs-refresh://t3-teatree/batch-1": "Loop anchor: docs refresh (t3-teatree/batch-1)",
    "redcard://signal/7": "Loop anchor: redcard (signal/7)",
    "skill-drift://o/r/f.md": "Loop anchor: skill drift (o/r/f.md)",
    "answer://event/9": "Loop anchor: answer (event/9)",
    "future-loop://x": "Loop anchor: future loop (x)",
    directive_impl_anchor(5): "Loop anchor: directive impl 5",
}
_REAL_WORK = (
    "https://github.com/souliane/teatree/issues/3274",
    "http://gitlab.example.com/acme/app/-/issues/7",
    "auto:feat/some-branch",
    "",
    "\u0663",
)


def test_a_loop_description_can_render_before_django_models_load() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from teatree.core.forge_url import loop_anchor_description\n"
                "print(loop_anchor_description('architectural-review://example'))"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )

    assert result.stdout.strip() == "Loop anchor: architectural review (example)"


def test_a_description_always_fits_the_ticket_label() -> None:
    url = f"docs-refresh://t3-teatree/{'x' * 200}"

    assert len(loop_anchor_description(url)) == Ticket.SHORT_DESCRIPTION_MAX_LENGTH


@pytest.mark.parametrize("url", [*_HIDDEN_ANCHORS, *_WORK_CARRYING_ROWS])
def test_every_loop_made_row_is_a_loop_row(url: str) -> None:
    assert is_loop_row_url(url)


@pytest.mark.parametrize(
    "url", [*_HIDDEN_ANCHORS, *(url for url in _WORK_CARRYING_ROWS if url != directive_impl_anchor(5))]
)
def test_a_loop_made_row_bar_a_directives_ticket_is_a_loop_turn_row(url: str) -> None:
    assert is_loop_row_url(url, own_turns=True)


@pytest.mark.parametrize("url", [*_REAL_WORK, directive_impl_anchor(5)])
def test_deliverable_work_is_never_a_loop_turn_row_even_when_a_loop_made_it(url: str) -> None:
    assert not is_loop_row_url(url, own_turns=True)


@pytest.mark.parametrize("url", _REAL_WORK)
def test_real_work_is_no_loop_row_and_has_no_description(url: str) -> None:
    assert not is_loop_row_url(url)
    assert not is_loop_anchor_url(url)
    assert loop_anchor_description(url) == ""


@pytest.mark.parametrize("url", [*_HIDDEN_ANCHORS, *(scheme.url("t3-teatree") for scheme in LoopAnchorScheme)])
def test_an_anchor_with_no_work_of_its_own_is_hidden(url: str) -> None:
    assert is_loop_anchor_url(url)


@pytest.mark.parametrize(
    "url", [scheme.url(key) for scheme in LoopAnchorScheme for key in ("t3-teatree", "weekly:2026-W48")]
)
def test_every_registered_loops_schedule_row_is_a_cadence_anchor(url: str) -> None:
    assert is_cadence_anchor_url(url)


@pytest.mark.parametrize("url", [*_REAL_WORK, "3274", _UMBRELLA, f"{_UMBRELLA}#owner-message=97", *_WORK_CARRYING_ROWS])
def test_no_other_row_is_a_cadence_anchor(url: str) -> None:
    assert not is_cadence_anchor_url(url)


@pytest.mark.parametrize("url", _WORK_CARRYING_ROWS)
def test_a_work_carrying_loop_row_is_not_hidden(url: str) -> None:
    assert not is_loop_anchor_url(url)


@pytest.mark.parametrize("url_and_text", [*_HIDDEN_ANCHORS.items(), *_WORK_CARRYING_ROWS.items()])
def test_every_loop_row_is_described_from_its_kind(url_and_text: tuple[str, str]) -> None:
    url, text = url_and_text
    assert loop_anchor_description(url) == text


class TestLoopAnchorQ(TestCase):
    def test_the_sql_twin_selects_exactly_the_rows_the_predicate_hides(self) -> None:
        registered = [scheme.url("registry") for scheme in LoopAnchorScheme]
        urls = [*_HIDDEN_ANCHORS, *registered, *_WORK_CARRYING_ROWS, *_REAL_WORK]
        for url in urls:
            Ticket.objects.create(issue_url=url, overlay="t3-teatree")

        selected = set(Ticket.objects.filter(loop_anchor_q("issue_url")).values_list("issue_url", flat=True))

        assert selected == {url for url in urls if is_loop_anchor_url(url)}
        assert selected == {*_HIDDEN_ANCHORS, *registered}


@pytest.mark.parametrize(
    ("issue_url", "expected"),
    [
        (f"{SYNTHETIC_LOOP_UMBRELLA_URL}#directive=5", ("directive", "5")),
        (f"{SYNTHETIC_LOOP_UMBRELLA_URL}#owner-message=12", ("owner-message", "12")),
        (f"{SYNTHETIC_LOOP_UMBRELLA_URL}#slack=C1:1.0", ("slack", "C1:1.0")),
        (f"{SYNTHETIC_LOOP_UMBRELLA_URL}#kind-only", ("kind-only", "")),
        (SYNTHETIC_LOOP_UMBRELLA_URL, ("", "")),
        ("https://github.com/souliane/teatree/issues/42#directive=5", ("", "")),
        ("", ("", "")),
    ],
)
def test_umbrella_row_splits_the_fragment_of_an_umbrella_url_only(issue_url: str, expected: tuple[str, str]) -> None:
    assert umbrella_row(issue_url) == expected
