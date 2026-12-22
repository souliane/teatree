import re
import time
from pathlib import Path
from unittest import mock

import pytest
import yaml

from teatree.quality import disclosure_registry
from teatree.quality.disclosure_registry import DisclosureRow, disclosures_in, parse_rows


def _row(pattern: str, *samples: str, shortfall: bool = False) -> DisclosureRow:
    return DisclosureRow(id="r", pattern=pattern, shortfall=shortfall, samples=samples)


class TestOnlyAStandaloneQuotedDocumentedNameIsAMention:
    def _row(self) -> DisclosureRow:
        return DisclosureRow(id="r", pattern="not verified", samples=("not verified",), names=("not verified",))

    @pytest.mark.parametrize(
        "text",
        [
            "- `not verified`",
            "* `not verified`:",
            "1. `not verified`",
            "`not verified`",
            "| `not verified` | what the gate refuses |",
            "intro\n\n- `not verified`\n- other",
        ],
    )
    def test_a_code_span_alone_in_its_item_cell_or_line_is_a_mention(self, text: str) -> None:
        assert self._row().excerpts(text) == []

    @pytest.mark.parametrize(
        "text",
        [
            "The rubric is `not verified` at this head.",
            "The gate refuses `not verified`.",
            "Phrases such as `not verified` are listed in the data file.",
            "`this is not verified yet`",
            "It is not verified.",
            "```\nnot verified\n",
            "```\nnot verified\n```",
            "> not verified",
            "- see `not verified` and more",
            "one ` here\n\nnot verified\n\ntwo ` there",
        ],
    )
    def test_the_same_words_in_a_sentence_a_quote_a_fence_or_bare_are_an_admission(self, text: str) -> None:
        assert self._row().excerpts(text) != []


class TestARowIsAliveOnlyWhileItFiresOnItsOwnSamples:
    def test_a_pattern_that_matches_every_sample_is_alive(self) -> None:
        assert _row("not verified", "this is not verified", "NOT VERIFIED").is_alive()

    @pytest.mark.parametrize("pattern", ["a^", "(unclosed", "this is not verified"])
    def test_a_dead_narrowed_or_broken_pattern_is_not(self, pattern: str) -> None:
        assert not _row(pattern, "this is not verified", "not verified").is_alive()

    def test_a_row_with_no_sample_proves_nothing(self) -> None:
        assert not _row("anything").is_alive()


class TestShortfallRows:
    def test_only_a_count_below_the_total_fires(self) -> None:
        row = _row(r"(\d+)/(\d+) pass", shortfall=True)
        assert row.excerpts("8/9 pass") == ["8/9 pass"]
        assert row.excerpts("9/9 pass") == []


def test_parse_rows_skips_what_is_malformed_instead_of_guessing() -> None:
    document = {"disclosures": [{"id": "a", "pattern": "x", "samples": ["x", 3]}, {"pattern": "no id"}, "text"]}
    rows = parse_rows(document)
    assert [row.id for row in rows] == ["a"]
    assert rows[0].samples == ("x",)
    assert parse_rows(None) == []
    assert parse_rows({"disclosures": "no"}) == []


def test_disclosures_in_pairs_each_row_with_its_excerpt() -> None:
    rows = [_row("alpha"), DisclosureRow(id="b", pattern="beta")]
    assert disclosures_in(rows, "alpha and `beta` and beta") == [("r", "alpha"), ("b", "beta"), ("b", "beta")]


def test_the_markup_is_scanned_once_however_many_rows_read_it() -> None:
    rows = [DisclosureRow(id=str(index), pattern=f"alpha{index}") for index in range(7)]
    with mock.patch.object(disclosure_registry, "scan_markup", wraps=disclosure_registry.scan_markup) as scan:
        disclosures_in(rows, "`alpha1` and alpha2")
    assert scan.call_count == 1


_REGISTRY = Path(__file__).resolve().parents[2] / "src/teatree/core/gates/merge_disclosures.yaml"
_PATTERNS = parse_rows(yaml.safe_load(_REGISTRY.read_text(encoding="utf-8")))
_SHAPES = {
    "a digit run": lambda n: "1" * n,
    "a digit run then words": lambda n: "1" * n + " criteria",
    "slash-separated digits": lambda n: "1/" * n,
    "repeated counts": lambda n: "1 of " * n,
    "a whitespace run": lambda n: " " * n,
    "tabs and newlines": lambda n: " \t\n" * n,
    "dashes": lambda n: "-" * n,
    "dash and space": lambda n: "- " * n,
    "colons": lambda n: ":" * n,
    "periods": lambda n: "." * n,
    "repeated subject words": lambda n: "the change is not " * n,
    "repeated keywords": lambda n: "criteria " * n,
    "repeated status words": lambda n: "status " * n,
    "list items": lambda n: "\n- 1" * n,
}
_SMALL, _GROWTH, _SLACK, _FLOOR = 10_000, 4, 2.5, 0.02


def _best_cpu_seconds(rx: re.Pattern[str], text: str) -> float:
    runs = []
    for _ in range(2):
        started = time.process_time()
        for _match in rx.finditer(text):
            pass
        runs.append(time.process_time() - started)
    return min(runs)


@pytest.mark.parametrize("row", _PATTERNS, ids=[row.id for row in _PATTERNS])
def test_every_registry_pattern_costs_time_in_proportion_to_the_input(row: DisclosureRow) -> None:
    """A pattern that rescans a long run from every position is quadratic, and a PR body is untrusted input."""
    rx = row.regex()
    for shape, make in _SHAPES.items():
        small = _best_cpu_seconds(rx, make(_SMALL))
        assert small < 2.0, f"{row.id} already stalls on {shape} at {_SMALL} units"
        large = _best_cpu_seconds(rx, make(_SMALL * _GROWTH))
        ratio = large / max(small, _FLOOR)
        assert ratio < _GROWTH * _SLACK, f"{row.id}: {_GROWTH}x of {shape} cost {ratio:.1f}x the CPU, not linear"
