"""The page-create dry run: what a create would do, decided before anything is written."""

import pytest

from teatree.backends.notion.blocks import build_blocks
from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.errors import NotionWriteNotLandedError, NotionWriteRefusedError
from teatree.backends.notion.pages import PageCreator, verify_landed, verify_written_blocks
from tests.teatree_backends.notion._fake_notion import FakeNotion

_BODY = "## Scope\n\nThe build service owns the build, never the request path.\n"


def _create(notion: FakeNotion, *, dry_run: bool) -> tuple[str, int]:
    creator = PageCreator(NotionClient(token="good"))
    blocks = build_blocks(_BODY)
    if dry_run:
        found = creator.dry_run(notion.page_id, title="CTO brief", blocks=blocks, markdown=_BODY)
    else:
        found = creator.create(notion.page_id, title="CTO brief", blocks=blocks, icon="", markdown=_BODY)
    return found.outcome, found.blocks


class TestDryRun:
    def test_a_dry_run_names_the_create_and_sends_no_write(self, notion: FakeNotion) -> None:
        outcome, blocks = _create(notion, dry_run=True)

        assert (outcome, blocks) == ("would create", 2)
        assert {method for method, _path in notion.requests} == {"GET"}
        assert notion.pages == {}

    def test_a_dry_run_reports_a_page_already_carrying_the_title_as_existing(self, notion: FakeNotion) -> None:
        assert _create(notion, dry_run=False)[0] == "created"

        assert _create(notion, dry_run=True)[0] == "exists"

    def test_a_dry_run_under_a_parent_outside_the_write_roots_is_refused(
        self, notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("teatree.backends.notion.write_guard.notion_write_roots", lambda _overlay: ([], []))

        with pytest.raises(NotionWriteRefusedError):
            _create(notion, dry_run=True)


def test_inline_images_are_verified_on_create_and_on_the_same_title_retry(notion: FakeNotion) -> None:
    body = "Before ![Chart](https://media.example/diagram(v2).png) after"
    creator = PageCreator(NotionClient(token="good"))
    blocks = build_blocks(body)
    created = creator.create(notion.page_id, title="Chart", blocks=blocks, icon="", markdown=body)
    retried = creator.dry_run(notion.page_id, title="Chart", blocks=blocks, markdown=body)

    assert created.outcome == "created"
    assert retried.outcome == "exists"
    assert retried.page_id == created.page_id


def test_a_same_title_page_with_a_different_image_is_refused(notion: FakeNotion) -> None:
    body = "![Chart](https://media.example/old.png)\nThis last paragraph is unchanged."
    creator = PageCreator(NotionClient(token="good"))
    creator.create(notion.page_id, title="Chart", blocks=build_blocks(body), icon="", markdown=body)
    revised = body.replace("old.png", "new.png")
    with pytest.raises(NotionWriteNotLandedError):
        creator.dry_run(notion.page_id, title="Chart", blocks=build_blocks(revised), markdown=revised)


def test_an_old_image_cannot_confirm_an_append_that_only_added_text(notion: FakeNotion) -> None:
    body = "![Chart](https://media.example/chart.png)\nThis last paragraph is unchanged."
    blocks = build_blocks(body)
    for block in blocks:
        notion.add(dict(block))
    notion.paragraph("The image failed to land.")
    notion.paragraph("This last paragraph is unchanged.")
    with pytest.raises(NotionWriteNotLandedError):
        verify_landed(NotionClient(token="good"), notion.page_id, markdown=body, expected_blocks=len(blocks), before=2)


def test_verify_an_image_inserted_between_existing_sections_using_its_receipt(notion: FakeNotion) -> None:
    body = "![Chart](https://media.example/diagram.png)"
    [image] = build_blocks(body)
    anchor = notion.paragraph("End of first section")
    notion.paragraph("Another section")
    inserted = notion.add(dict(image), after=anchor)
    verify_written_blocks(
        NotionClient(token="good"), notion.page_id, markdown=body, expected_blocks=1, written_ids=[inserted]
    )


def test_an_image_receipt_for_a_different_block_cannot_confirm_the_write(notion: FakeNotion) -> None:
    body = "![Chart](https://media.example/diagram.png)"
    [image] = build_blocks(body)
    notion.add(dict(image))
    wrong = notion.paragraph("Unrelated block")
    with pytest.raises(NotionWriteNotLandedError):
        verify_written_blocks(
            NotionClient(token="good"), notion.page_id, markdown=body, expected_blocks=1, written_ids=[wrong]
        )


def test_prepending_multiple_batches_keeps_them_in_order_before_existing_content(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("teatree.backends.notion.client.APPEND_BATCH_SIZE", 1)
    original = notion.paragraph("Existing")
    client = NotionClient(token="good")
    inserted = client.append_block_children(notion.page_id, build_blocks("First\n\nSecond"), after=None)
    assert [notion.text_of(block["id"]) for block in inserted] == ["First", "Second"]
    assert notion.children[notion.page_id] == [*(block["id"] for block in inserted), original]
