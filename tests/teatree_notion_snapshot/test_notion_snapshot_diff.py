"""Parsing a captured body into blocks, and diffing two of them.

The parser's load-bearing job is normalisation: a heading someone commented on
comes back wrapped in a ``<span discussion-urls=…>`` carrying the discussion id,
so without stripping it every commented heading reads as edited on every diff —
a real, observed false positive on a heavily-reviewed page.
"""

import pytest

from teatree.notion_snapshot.blocks import parse_blocks, strip_discussion_spans
from teatree.notion_snapshot.diff import diff_blocks, line_diff, word_segments

_COMMENTED_HEADING = (
    '## <span discussion-urls="discussion://c8f2e1a0-1111-2222-3333-444455556666">Shipping costs</span>'
)


class TestStrippingDiscussionWrappers:
    def test_keeps_the_wrapped_text(self) -> None:
        assert strip_discussion_spans(_COMMENTED_HEADING) == "## Shipping costs"

    def test_leaves_an_unrelated_span_intact(self) -> None:
        text = '<span class="tag">beta</span> shipped'

        assert strip_discussion_spans(text) == text

    def test_drops_only_the_wrapper_when_a_plain_span_is_nested_inside(self) -> None:
        text = '<span discussion-urls="discussion://x">a <span class="k">b</span> c</span>'

        assert strip_discussion_spans(text) == 'a <span class="k">b</span> c'

    def test_survives_a_stray_closing_tag(self) -> None:
        assert strip_discussion_spans("plain</span> tail") == "plain</span> tail"


class TestParsingABody:
    def test_labels_each_block_with_its_section_and_nearest_heading(self) -> None:
        blocks = parse_blocks(
            "\n".join(
                [
                    "## Scope",
                    "",
                    "### Price hold",
                    "",
                    "The price is held for 2 hours.",
                ]
            )
        )

        paragraph = blocks[-1]
        assert paragraph.kind == "para"
        assert paragraph.section == "Scope"
        assert paragraph.heading == "Price hold"

    def test_reads_a_fenced_code_block_as_one_unit(self) -> None:
        blocks = parse_blocks("```gherkin\nGiven a voucher\nWhen it expires\n```")

        assert [block.kind for block in blocks] == ["code"]
        assert blocks[0].text.splitlines() == ["```gherkin", "Given a voucher", "When it expires", "```"]

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ("<tr>\n<td>Field</td>\n<td>Type</td>\n</tr>", "Field | Type"),
            ("| Field | Type |", "| Field | Type |"),
        ],
    )
    def test_reads_a_table_row_as_one_unit_from_either_renderer(self, body: str, expected: str) -> None:
        blocks = parse_blocks(body)

        assert [block.kind for block in blocks] == ["row"]
        assert blocks[0].text == expected

    def test_drops_structural_scaffolding_and_separator_rows(self) -> None:
        blocks = parse_blocks("<table>\n<tbody>\n| a | b |\n|---|---|\n</tbody>\n</table>\n<empty-block />")

        assert [block.text for block in blocks] == ["| a | b |"]

    def test_distinguishes_a_list_item_from_a_paragraph(self) -> None:
        blocks = parse_blocks("- first\n1. second\nplain prose")

        assert [block.kind for block in blocks] == ["bullet", "bullet", "para"]

    @pytest.mark.parametrize("line", ["> a quoted note", "<callout icon='x'>", "</callout>"])
    def test_reads_a_callout_from_either_renderer(self, line: str) -> None:
        assert [block.kind for block in parse_blocks(line)] == ["callout"]

    def test_reads_an_unterminated_fence_to_the_end_of_the_body(self) -> None:
        blocks = parse_blocks("```gherkin\nGiven a voucher\nWhen it expires")

        assert [block.kind for block in blocks] == ["code"]
        assert blocks[0].text.endswith("When it expires")


class TestDiffingTwoBodies:
    def test_reports_nothing_for_two_identical_bodies(self) -> None:
        body = "## Scope\n\nThe price is held for 2 hours.\n\n- one\n- two"

        assert diff_blocks(parse_blocks(body), parse_blocks(body)) == []

    def test_reports_nothing_when_the_only_difference_is_a_new_comment(self) -> None:
        before = "## Shipping costs\n\nbody text"
        after = f"{_COMMENTED_HEADING}\n\nbody text"

        assert diff_blocks(parse_blocks(before), parse_blocks(after)) == []

    def test_pairs_an_edited_paragraph_instead_of_reporting_two_unrelated_blocks(self) -> None:
        before = parse_blocks("The price is held for 2 hours after checkout.")
        after = parse_blocks("The price is held for 5 hours after checkout.")

        [change] = diff_blocks(before, after)
        assert change.change == "changed"
        assert change.before is not None
        assert change.after is not None
        assert "2 hours" in change.before.text
        assert "5 hours" in change.after.text

    def test_reports_an_unrelated_replacement_as_a_removal_and_an_addition(self) -> None:
        before = parse_blocks("Returns go to the front desk first.")
        after = parse_blocks("Sub-pages hold the per-shop size tables.")

        assert sorted(change.change for change in diff_blocks(before, after)) == ["added", "removed"]

    def test_carries_the_nearest_heading_on_each_change(self) -> None:
        before = parse_blocks("## Scope\n\n### Validity\n\nheld for 2 hours")
        after = parse_blocks("## Scope\n\n### Validity\n\nheld for 5 hours")

        [change] = diff_blocks(before, after)
        assert change.anchor.section == "Scope"
        assert change.anchor.heading == "Validity"

    def test_does_not_pair_a_table_row_with_a_paragraph(self) -> None:
        before = parse_blocks("| size | 3.2 |")
        after = parse_blocks("size | 3.2")

        assert sorted(change.change for change in diff_blocks(before, after)) == ["added", "removed"]

    def test_reports_a_trailing_deletion_as_a_removal(self) -> None:
        before = parse_blocks("alpha text here\nomega text here")
        after = parse_blocks("alpha text here")

        [change] = diff_blocks(before, after)
        assert change.change == "removed"
        assert change.before is not None
        assert change.before.text == "omega text here"

    def test_keeps_an_added_block_next_to_the_prose_it_follows(self) -> None:
        before = parse_blocks("alpha text here\nomega text here")
        after = parse_blocks("alpha text here\nbrand new middle line\nomega text here")

        [change] = diff_blocks(before, after)
        assert change.change == "added"
        assert change.after is not None
        assert change.after.text == "brand new middle line"


class TestWordLevelDetail:
    def test_marks_only_the_words_that_moved(self) -> None:
        left, right = word_segments("held for 2 hours", "held for 5 hours")

        assert [(segment.changed, segment.text) for segment in left] == [
            (False, "held for "),
            (True, "2"),
            (False, " hours"),
        ]
        assert [(segment.changed, segment.text) for segment in right] == [
            (False, "held for "),
            (True, "5"),
            (False, " hours"),
        ]

    def test_joins_two_changes_separated_only_by_a_space(self) -> None:
        _left, right = word_segments("keep a b keep", "keep x y keep")

        assert [segment.text for segment in right if segment.changed] == ["x y"]

    def test_marks_a_pure_insertion_on_the_newer_side_only(self) -> None:
        left, right = word_segments("alpha omega", "alpha beta omega")

        assert not any(segment.changed for segment in left)
        assert [segment.text for segment in right if segment.changed] == ["beta "]

    def test_marks_a_pure_deletion_on_the_older_side_only(self) -> None:
        left, right = word_segments("alpha beta omega", "alpha omega")

        assert [segment.text for segment in left if segment.changed] == ["beta "]
        assert not any(segment.changed for segment in right)


class TestCodeBlockDetail:
    def test_marks_changed_lines_on_both_sides(self) -> None:
        left, right = line_diff("one\ntwo\nthree", "one\nTWO\nthree")

        assert [(line.marker, line.text) for line in left] == [(" ", "one"), ("-", "two"), (" ", "three")]
        assert [(line.marker, line.text) for line in right] == [(" ", "one"), ("+", "TWO"), (" ", "three")]

    def test_marks_an_inserted_line_on_the_newer_side_only(self) -> None:
        left, right = line_diff("one\nthree", "one\ntwo\nthree")

        assert [line.marker for line in left] == [" ", " "]
        assert [(line.marker, line.text) for line in right if line.marker == "+"] == [("+", "two")]

    def test_marks_a_deleted_line_on_the_older_side_only(self) -> None:
        left, right = line_diff("one\ntwo\nthree", "one\nthree")

        assert [(line.marker, line.text) for line in left if line.marker == "-"] == [("-", "two")]
        assert [line.marker for line in right] == [" ", " "]
