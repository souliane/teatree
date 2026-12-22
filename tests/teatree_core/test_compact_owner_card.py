"""A card in Slack is short: its ref and kind first, its subject as a link, one line per option, no constant lines."""

from dataclasses import replace

from django.test import TestCase

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.models import DeferredQuestion
from teatree.core.owner_question_message import render_blocks, render_text
from tests._owner_channel import OWNER_CARD

ISSUE = "https://gitlab.com/acme/app/-/issues/7"
NOTION = "https://www.notion.so/acme/Plan-0123456789abcdef0123456789abcdef"


def _row(**card_fields: object) -> DeferredQuestion:
    card = replace(OWNER_CARD, about=CardSubject.issue(ISSUE, "Fix the login page"), **card_fields)
    return DeferredQuestion.record("Merge it now?", card=card, composed=True, dedupe_marker="merge-ask:7")


def _texts(blocks: list[dict]) -> list[str]:
    found = []
    for block in blocks:
        if text := block.get("text", {}).get("text"):
            found.append(text)
        found += [element["text"] for element in block.get("elements", []) if element.get("type") == "mrkdwn"]
    return found


class TestCompactCard(TestCase):
    def test_the_ref_and_kind_come_first_and_the_subject_link_second(self) -> None:
        row = _row()

        first, second, *_ = render_text(row).splitlines()

        assert first == f"ref: question {row.pk} · merge ask"
        assert second == f"<{ISSUE}|Fix the login page>"
        assert _texts(render_blocks(row))[0] == f"{first}\n{second}"

    def test_no_line_is_the_same_on_every_card(self) -> None:
        row = _row()
        text = render_text(row)
        shown = " ".join(_texts(render_blocks(row)))

        for constant in ("If you do not answer", "Or reply in this thread", "Tap an option above"):
            assert constant not in text
            assert constant not in shown

    def test_each_option_is_one_line_with_its_button_beside_it(self) -> None:
        row = _row()

        rows = [block for block in render_blocks(row) if "accessory" in block]

        assert [(block["accessory"]["text"]["text"], block["text"]["text"]) for block in rows] == [
            ("Yes", "*Yes* (recommended): I go ahead."),
            ("No", "*No*: I leave it as it is."),
        ]
        assert rows[0]["accessory"]["style"] == "primary"
        assert not any(block["type"] == "actions" for block in render_blocks(row))

    def test_a_known_link_is_shown_in_words_and_none_is_invented(self) -> None:
        with_link = _row(links=(("Notion page", NOTION),))
        without = DeferredQuestion.record(
            "Publish the post?", card=replace(OWNER_CARD, about=CardSubject.factory("The widget rollout plan"))
        )

        assert f"Links: <{NOTION}|Notion page>" in render_text(with_link).splitlines()
        assert "Links:" not in render_text(without)
        assert render_text(without).splitlines()[1] == "About: The widget rollout plan"
