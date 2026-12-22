"""The owned-section write contract, exercised end to end against a fake Notion."""

import httpx
import pytest

from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.errors import NotionAmbiguousSectionError, NotionWriteNotLandedError
from teatree.backends.notion.sections import SectionLocator, SectionWriter, normalize_heading
from tests.teatree_backends.notion._fake_notion import FakeNotion

CANONICAL = "🔧 Garden — planting plan"
BODY = "### Delivered in\n\n- MR !1, 12 files\n\n### NOT verified\n\nThe live deployment push."


def _writer(notion: FakeNotion) -> tuple[SectionWriter, SectionLocator, NotionClient]:
    client = NotionClient(token="good")
    locator = SectionLocator(client, canonical=CANONICAL)
    return SectionWriter(client, locator), locator, client


class TestHeadingNormalization:
    @pytest.mark.parametrize(
        "heading",
        [
            '## 🔧 Garden — planting plan {toggle="true"}',
            "🔧 Garden — planting plan",
            "Garden - Planting Plan",
            "🔧  Garden \u2013 planting  plan",
        ],
    )
    def test_every_surface_form_reduces_to_the_same_key(self, heading: str) -> None:
        assert normalize_heading(heading) == "garden - planting plan"

    def test_a_different_skills_section_is_not_claimed(self) -> None:
        assert normalize_heading("🧪 Kitchen — shopping list") != normalize_heading(CANONICAL)


class TestSectionResolution:
    def test_a_toggle_headings_body_is_its_children(self, notion: FakeNotion) -> None:
        notion.paragraph("PRD body nobody may touch")
        heading = notion.heading(CANONICAL, toggle=True)
        notion.blocks[heading]["has_children"] = True
        owned = notion.paragraph("old delivery notes", parent=heading)

        _, locator, _ = _writer(notion)
        section = locator.resolve(notion.page_id)

        assert section is not None
        assert section.toggle is True
        assert section.body_block_ids == (owned,)

    def test_a_plain_headings_body_stops_at_the_next_h2(self, notion: FakeNotion) -> None:
        heading = notion.heading(CANONICAL)
        first = notion.paragraph("old notes")
        second = notion.paragraph("more old notes")
        notion.heading("🧪 Kitchen — shopping list")
        notion.paragraph("the other skill's body")

        _, locator, _ = _writer(notion)
        section = locator.resolve(notion.page_id)

        assert section is not None
        assert section.heading_id == heading
        assert section.body_block_ids == (first, second)

    def test_two_matching_headings_stop_the_write(self, notion: FakeNotion) -> None:
        notion.heading(CANONICAL, toggle=True)
        notion.heading(CANONICAL, toggle=True)

        _, locator, _ = _writer(notion)

        with pytest.raises(NotionAmbiguousSectionError, match="A duplicate means an earlier run went wrong"):
            locator.resolve(notion.page_id)

    def test_an_absent_section_resolves_to_none(self, notion: FakeNotion) -> None:
        notion.paragraph("just the PRD body")

        _, locator, _ = _writer(notion)

        assert locator.resolve(notion.page_id) is None


class TestSectionReplace:
    @pytest.mark.parametrize("toggle", [False, True])
    def test_changing_one_paragraph_keeps_all_three_discussions_on_their_blocks(
        self, notion: FakeNotion, *, toggle: bool
    ) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, "First paragraph\n\nMiddle paragraph\n\nLast paragraph", toggle=toggle)
        section = locator.resolve(notion.page_id)
        assert section is not None
        first, middle, last = section.body_block_ids
        for anchor in (first, middle, last):
            notion.comment_on(anchor, "Open question")
        notion.requests.clear()
        result = writer.replace(notion.page_id, section, "First paragraph\n\nRevised middle\n\nLast paragraph")

        after = locator.resolve(notion.page_id)
        assert after is not None and after.body_block_ids == (first, middle, last)
        assert notion.text_of(middle) == "Revised middle"
        assert result.blocks_written == 1 and result.blocks_archived == 0
        assert [(verb, path) for verb, path in notion.requests if verb != "GET"] == [("PATCH", f"/blocks/{middle}")]

    @pytest.mark.parametrize("concurrent_change", ["move", "edit", "comment"])
    def test_a_block_that_changed_during_append_is_kept(
        self, notion: FakeNotion, monkeypatch: pytest.MonkeyPatch, concurrent_change: str
    ) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, "Old paragraph")
        section = locator.resolve(notion.page_id)
        assert section is not None
        (stale,) = section.body_block_ids
        append = notion._append_response

        def append_with_concurrent_change(request: httpx.Request, block_id: str) -> httpx.Response:
            response = append(request, block_id)
            if concurrent_change == "move":
                notion.children[section.heading_id].remove(stale)
                notion.children[notion.page_id].append(stale)
            elif concurrent_change == "edit":
                notion.blocks[stale]["paragraph"]["rich_text"][0]["text"]["content"] = "New owner edit"
            else:
                notion.comment_on(stale, "Please keep this paragraph")
            return response

        monkeypatch.setattr(notion, "_append_response", append_with_concurrent_change)
        with pytest.raises(NotionWriteNotLandedError):
            writer.replace(notion.page_id, section, "- Updated list item")

        assert stale not in notion.archived

    def test_a_discussion_on_a_nested_block_survives_removal_of_its_parent(self, notion: FakeNotion) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, "<details>\n<summary>Notes</summary>\nOriginal paragraph\n</details>")
        section = locator.resolve(notion.page_id)
        assert section is not None
        (parent,) = section.body_block_ids
        (child,) = notion.children[parent]
        notion.comment_on(child, "Please retain this discussion")
        notion.requests.clear()

        with pytest.raises(NotionWriteNotLandedError, match="discussion"):
            writer.replace(notion.page_id, section, "- New list item")

        assert all(method == "GET" for method, _path in notion.requests)
        assert notion.children[parent] == [child]

    @pytest.mark.parametrize(
        ("old", "new", "edited_index"),
        [
            (
                "<details>\n<summary>Notes</summary>\nFirst\nLast\n</details>",
                "<details>\n<summary>Notes</summary>\nEdited\nLast\n</details>",
                0,
            ),
            ("| Name |\n| --- |\n| First |", "| Name |\n| --- |\n| Edited |", 1),
        ],
    )
    def test_editing_a_nested_leaf_retains_its_parent_and_sibling_discussions(
        self, notion: FakeNotion, old: str, new: str, edited_index: int
    ) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, old)
        section = locator.resolve(notion.page_id)
        assert section is not None
        (parent,) = section.body_block_ids
        children = tuple(notion.children[parent])
        for block_id in (parent, *children):
            notion.comment_on(block_id, "A discussion to preserve")
        notion.requests.clear()
        result = writer.replace(notion.page_id, section, new)

        assert result.blocks_written == 1 and result.blocks_archived == 0
        assert tuple(notion.children[parent]) == children
        assert [(verb, path) for verb, path in notion.requests if verb != "GET"] == [
            ("PATCH", f"/blocks/{children[edited_index]}")
        ]

    def test_an_identical_publication_sends_no_write(self, notion: FakeNotion) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, BODY)
        section = locator.resolve(notion.page_id)
        assert section is not None
        notion.requests.clear()
        result = writer.replace(notion.page_id, section, BODY)

        assert (result.blocks_written, result.blocks_archived) == (0, 0)
        assert all(verb == "GET" for verb, _path in notion.requests)

    def test_an_unconfirmed_insertion_leaves_the_original_body_available(self, notion: FakeNotion) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, "Old paragraph")
        section = locator.resolve(notion.page_id)
        assert section is not None
        notion.suppress_appends = True

        with pytest.raises(NotionWriteNotLandedError):
            writer.replace(notion.page_id, section, "- New list item")

        after = locator.resolve(notion.page_id)
        assert after is not None and after.body_block_ids == section.body_block_ids
        assert notion.text_of(after.body_block_ids[0]) == "Old paragraph"

    def test_an_append_receipt_without_a_visible_replacement_keeps_the_old_content(
        self, notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, "Old paragraph")
        section = locator.resolve(notion.page_id)
        assert section is not None

        def acknowledge_only(_request: httpx.Request, _block_id: str) -> httpx.Response:
            return httpx.Response(200, json={"results": [{"id": "missing-replacement"}]})

        monkeypatch.setattr(notion, "_append_response", acknowledge_only)
        with pytest.raises(NotionWriteNotLandedError):
            writer.replace(notion.page_id, section, "- New list item")

        assert notion.children[section.heading_id] == list(section.body_block_ids)

    @pytest.mark.parametrize("toggle", [False, True])
    def test_an_intro_can_be_inserted_before_the_first_discussion(self, notion: FakeNotion, *, toggle: bool) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, "Opening", toggle=toggle)
        section = locator.resolve(notion.page_id)
        assert section is not None
        (first,) = section.body_block_ids
        notion.comment_on(first, "Attached to the opening")
        writer.replace(notion.page_id, section, "Introduction\n\nOpening")
        after = locator.resolve(notion.page_id)
        assert after is not None
        added, kept = after.body_block_ids
        assert kept == first and notion.text_of(added) == "Introduction"

    def test_reordering_preserves_an_unchanged_block_after_a_new_paragraph(self, notion: FakeNotion) -> None:
        writer, locator, _ = _writer(notion)
        writer.create(notion.page_id, "First\n\nLast")
        section = locator.resolve(notion.page_id)
        assert section is not None
        first, last = section.body_block_ids
        notion.comment_on(last, "This note refers to the last paragraph")
        writer.replace(notion.page_id, section, "First\n\nInserted\n\nLast")

        after = locator.resolve(notion.page_id)
        assert after is not None
        assert [notion.text_of(block) for block in after.body_block_ids] == ["First", "Inserted", "Last"]
        assert (after.body_block_ids[0], after.body_block_ids[-1]) == (first, last)

    def test_replacing_leaves_every_other_block_untouched(self, notion: FakeNotion) -> None:
        prd_body = notion.paragraph("High level description")
        heading = notion.heading(CANONICAL, toggle=True)
        notion.blocks[heading]["has_children"] = True
        stale = notion.paragraph("stale delivery notes", parent=heading)
        other_skill = notion.heading("🧪 Kitchen — shopping list")

        writer, _, _ = _writer(notion)
        section = writer._locator.resolve(notion.page_id)
        assert section is not None
        result = writer.replace(notion.page_id, section, BODY)

        assert result.outcome == "replaced"
        assert notion.archived == [stale], "only the section's own body blocks are archived"
        assert prd_body in notion.children[notion.page_id]
        assert other_skill in notion.children[notion.page_id]
        assert "Delivered in" in " ".join(notion.body_texts(heading))
        assert "stale delivery notes" not in " ".join(notion.body_texts(heading))

    def test_the_heading_block_survives_so_its_discussions_do(self, notion: FakeNotion) -> None:
        heading = notion.heading(CANONICAL, toggle=True)
        notion.paragraph("stale", parent=heading)

        writer, locator, _ = _writer(notion)
        section = locator.resolve(notion.page_id)
        assert section is not None
        writer.replace(notion.page_id, section, BODY)

        assert heading not in notion.archived
        resolved = locator.resolve(notion.page_id)
        assert resolved is not None
        assert resolved.heading_id == heading

    def test_a_plain_section_body_lands_between_its_own_headings(self, notion: FakeNotion) -> None:
        heading = notion.heading(CANONICAL)
        stale = notion.paragraph("stale notes")
        next_heading = notion.heading("🧪 Kitchen — shopping list")

        writer, locator, _ = _writer(notion)
        section = locator.resolve(notion.page_id)
        assert section is not None
        writer.replace(notion.page_id, section, BODY)

        order = notion.children[notion.page_id]
        assert stale not in order
        assert order.index(heading) < order.index(next_heading)
        between = order[order.index(heading) + 1 : order.index(next_heading)]
        assert "Delivered in" in " ".join(notion.text_of(block_id) for block_id in between)

    def test_a_write_that_does_not_land_is_reported_as_failed(self, notion: FakeNotion) -> None:
        heading = notion.heading(CANONICAL, toggle=True)
        notion.paragraph("stale", parent=heading)

        writer, locator, _ = _writer(notion)
        section = locator.resolve(notion.page_id)
        assert section is not None
        notion.suppress_appends = True

        with pytest.raises(NotionWriteNotLandedError, match="does not contain"):
            writer.replace(notion.page_id, section, BODY)

    def test_surviving_old_blocks_are_reported_as_failed(self, notion: FakeNotion) -> None:
        heading = notion.heading(CANONICAL, toggle=True)
        notion.paragraph("stale", parent=heading)

        writer, locator, _ = _writer(notion)
        section = locator.resolve(notion.page_id)
        assert section is not None
        notion.suppress_deletes = True

        with pytest.raises(NotionWriteNotLandedError, match="old block"):
            writer.replace(notion.page_id, section, BODY)


class TestSectionCreate:
    def test_a_changed_middle_link_fails_creation_read_back(
        self, notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        append = notion._append_response

        def append_with_wrong_link(request: httpx.Request, block_id: str) -> httpx.Response:
            response = append(request, block_id)
            heading = notion.children[notion.page_id][0]
            middle = notion.children[heading][1]
            notion.blocks[middle]["paragraph"]["rich_text"][0]["text"]["link"]["url"] = "https://example.org/stale"
            return response

        monkeypatch.setattr(notion, "_append_response", append_with_wrong_link)
        writer, _, _ = _writer(notion)
        with pytest.raises(NotionWriteNotLandedError):
            writer.create(
                notion.page_id, "Opening paragraph\n\n[Read more](https://example.org/current)\n\nClosing paragraph"
            )

    def test_creating_appends_a_toggle_heading_with_the_canonical_string(self, notion: FakeNotion) -> None:
        notion.paragraph("High level description")

        writer, locator, _ = _writer(notion)
        result = writer.create(notion.page_id, BODY)

        assert result.outcome == "created"
        section = locator.resolve(notion.page_id)
        assert section is not None
        assert section.heading_text == CANONICAL
        assert section.toggle is True
        assert "Delivered in" in " ".join(notion.body_texts(section.heading_id))

    def test_creating_twice_would_be_caught_as_a_duplicate(self, notion: FakeNotion) -> None:
        writer, _, _ = _writer(notion)
        writer.create(notion.page_id, BODY)

        notion.requests.clear()
        with pytest.raises(NotionAmbiguousSectionError):
            writer.create(notion.page_id, BODY)
        assert all(method == "GET" for method, _path in notion.requests)
