"""The owner-question message: the approved layout as plain text and as Slack blocks."""

import dataclasses
import datetime as dt
import re
from typing import Any, cast

from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard, word_count
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.owner_question_message import (
    answered_line,
    bump_text,
    closed_message,
    render_blocks,
    render_text,
    shown_problems_for,
    withheld_message,
)
from tests._owner_channel import legacy_owner_row

_SAMPLE_QUESTION = "Can you mention the bot once (type @ and its name) in any Slack channel?"
_SAMPLE_WHY = "This tells me whether it is set up for channels or only for our direct messages."
_SAMPLE_CARD = QuestionCard(
    decision=AdminDecision.ARCHITECTURE,
    checked=("The bot answers direct messages.",),
    blocker="Only the owner can say which setup is wanted.",
    why=_SAMPLE_WHY,
    options=(
        CardOption("Done", "I check which setup is installed.", recommended=True),
        CardOption("Later", "I ask you again later."),
    ),
)
_SAMPLE_TEXT = """\
ref: question {ref} \u00b7 architecture

Can you mention the bot once (type @ and its name) in any Slack channel?
This tells me whether it is set up for channels or only for our direct messages.

What I checked:
- The bot answers direct messages.

*Done* (recommended): I check which setup is installed.
*Later*: I ask you again later."""

_CHECKED_BLOCK = "What I checked:\n- The bot answers direct messages."


def _checked_block(row: DeferredQuestion) -> str:
    facts = row.evidence.get("checked", [])
    return "\n".join(["What I checked:", *(f"- {fact}" for fact in facts)]) if facts else ""


_NO_OPTIONS_TEXT = """\
ref: question {ref} \u00b7 irreversible

Can I archive the old widget logs?
They take space and nobody reads them.

What I checked:
- The logs are older than a year.

Reply here with your decision in your own words; that closes this card."""

_DRAFT_TEXT = """\
ref: question {ref} \u00b7 public post

May I post this reply for you?
A drafted answer is waiting, and nothing is posted until you decide.

> Thanks, alice. The fix ships on Monday.

What I checked:
- A reply was drafted.

*Post it* (recommended): I post the reply as written.
*Do not post*: I drop the reply."""

_LEGACY_TEXT = """\
ref: question {ref} \u00b7 public post

Should the acme widget go to production?

*Yes*: I record this as your answer.
*No*: I record this as your answer."""

_LARGEST_QUESTION = "Which of these four rollout plans should the acme widget team follow?"
_LARGEST_QUOTE = (
    "We could ship the widget to alice and bob first, then wait one full week before opening it to everyone "
    "else, which keeps the support load small and gives us time to fix whatever they find, and we would also "
    "write a short note for the support team so that nobody is surprised when questions arrive."
)
_LARGEST_TEXT = """\
ref: question {ref} \u00b7 architecture

Which of these four rollout plans should the acme widget team follow?
Each plan trades speed against the risk of a bad release.

> We could ship the widget to alice and bob first, then wait one full week before opening it to everyone else, \
which keeps the support load small and gives us time to fix whatever they find, and we would also write a short \
note for the support team so that nobody is surprised when questions arrive.

What I checked:
- Four plans were drawn up.

*Staged* (recommended): I ship to alice and bob first and wait a week.
*Everyone*: I ship to everybody today.
*Trial*: I ship to bob only and watch it.
*Hold*: I ship nothing until you say so."""


def _card_row(question: str, card: QuestionCard) -> DeferredQuestion:
    """A card row as stored before cards named their subject: it renders and is checked exactly as it was."""
    return DeferredQuestion.objects.create(
        question=question,
        audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        options_json=card.options_json(),
        evidence=card.to_evidence(),
    )


def _no_options_row() -> DeferredQuestion:
    card = QuestionCard(
        decision=AdminDecision.IRREVERSIBLE,
        checked=("The logs are older than a year.",),
        blocker="Archiving cannot be undone.",
        why="They take space and nobody reads them.",
    )
    return _card_row("Can I archive the old widget logs?", card)


def _draft_row() -> DeferredQuestion:
    card = QuestionCard(
        decision=AdminDecision.PUBLIC_POST,
        checked=("A reply was drafted.",),
        blocker="Only the owner approves a post made in their name.",
        why="A drafted answer is waiting, and nothing is posted until you decide.",
        options=(
            CardOption("Post it", "I post the reply as written.", recommended=True),
            CardOption("Do not post", "I drop the reply."),
        ),
        quoted="Thanks, alice. The fix ships on Monday.",
    )
    return _card_row("May I post this reply for you?", card)


def _largest_row() -> DeferredQuestion:
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("Four plans were drawn up.",),
        blocker="Only the owner picks the rollout.",
        why="Each plan trades speed against the risk of a bad release.",
        options=(
            CardOption("Staged", "I ship to alice and bob first and wait a week.", recommended=True),
            CardOption("Everyone", "I ship to everybody today."),
            CardOption("Trial", "I ship to bob only and watch it."),
            CardOption("Hold", "I ship nothing until you say so."),
        ),
        quoted=_LARGEST_QUOTE,
    )
    return _card_row(_LARGEST_QUESTION, card)


def _legacy_row() -> DeferredQuestion:
    return legacy_owner_row(
        "Should the acme widget go to production?",
        options_json='[{"label": "Yes"}, {"label": "No"}]',
    )


def _answered(row: DeferredQuestion, answer: str) -> DeferredQuestion:
    answered = row.apply_answer(answer, resolved_via="slack")
    assert answered is not None
    return answered


def _all_shapes() -> dict[str, tuple[DeferredQuestion, str]]:
    return {
        "sample": (_card_row(_SAMPLE_QUESTION, _SAMPLE_CARD), _SAMPLE_TEXT),
        "no options": (_no_options_row(), _NO_OPTIONS_TEXT),
        "largest": (_largest_row(), _LARGEST_TEXT),
        "draft": (_draft_row(), _DRAFT_TEXT),
        "legacy": (_legacy_row(), _LEGACY_TEXT),
    }


def _blocks(row: DeferredQuestion) -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", render_blocks(row))


def _lines_of(blocks: list[dict[str, Any]]) -> list[str]:
    """The text lines the blocks show, in order, as the plain text spells them (the question unbolded)."""
    lines: list[str] = []
    for index, block in enumerate(blocks):
        texts = [block["text"]["text"]] if block["type"] == "section" else [e["text"] for e in block["elements"]]
        for text in texts:
            first, *rest = text.split("\n")
            lines += [first.removeprefix("*").removesuffix("*") if index == 1 else first, *rest]
    return lines


def _buttons(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [block["accessory"] for block in blocks if "accessory" in block]


_MR = "https://git.acme.example/widgets/pulls/7"


class TestANewCardNamesItsSubject(TestCase):
    def test_the_subject_link_follows_the_ref_line(self) -> None:
        card = dataclasses.replace(_SAMPLE_CARD, about=CardSubject.merge_request(_MR, "Mention the bot", head="c" * 40))
        row = DeferredQuestion.record(_SAMPLE_QUESTION, card=card)

        head, rest = _SAMPLE_TEXT.format(ref=row.pk).split("\n", 1)
        assert render_text(row) == f"{head}\n<{_MR}|Mention the bot> at commit cccccccccccc\n{rest}"
        assert _lines_of(_blocks(row))[:2] == [head, f"<{_MR}|Mention the bot> at commit cccccccccccc"]
        assert shown_problems_for(row) == []

    def test_a_planning_card_heads_with_grilling_and_the_ticket_link(self) -> None:
        issue = "https://git.acme.example/widgets/issues/5"
        card = dataclasses.replace(_SAMPLE_CARD, about=CardSubject.issue(issue, "Ship the widget"))
        row = DeferredQuestion.record(_SAMPLE_QUESTION, dedupe_marker="planning:5:rollout", card=card)

        assert render_text(row).splitlines()[1] == f"Grilling <{issue}>"
        assert _lines_of(_blocks(row))[1] == f"Grilling <{issue}>"
        assert shown_problems_for(row) == []


class TestTheApprovedSample(TestCase):
    def test_the_approved_sample_renders_byte_for_byte(self) -> None:
        row = _card_row(_SAMPLE_QUESTION, _SAMPLE_CARD)

        text = render_text(row)

        assert text == _SAMPLE_TEXT.format(ref=row.pk)
        assert word_count(text) == 44 + word_count(_CHECKED_BLOCK)
        blocks_text = str(render_blocks(row))
        assert "The bot answers direct messages." in blocks_text
        assert "Only the owner can say which setup is wanted." not in text
        assert "Only the owner can say which setup is wanted." not in blocks_text
        assert row.evidence["blocker"] == "Only the owner can say which setup is wanted."
        assert row.evidence["checked"] == ["The bot answers direct messages."]


class TestTheGoldens(TestCase):
    def test_golden_text(self) -> None:
        for name, (row, golden) in _all_shapes().items():
            with self.subTest(shape=name):
                assert render_text(row) == golden.format(ref=row.pk)

    def test_golden_blocks(self) -> None:
        row = _card_row(_SAMPLE_QUESTION, _SAMPLE_CARD)

        assert render_blocks(row) == [
            {"type": "section", "text": {"type": "mrkdwn", "text": f"ref: question {row.pk} \u00b7 architecture"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*{_SAMPLE_QUESTION}*\n{_SAMPLE_WHY}"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": _CHECKED_BLOCK}},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*Done* (recommended): I check which setup is installed."},
                "accessory": {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Done"},
                    "action_id": "owner-question-option-1",
                    "value": "1",
                    "style": "primary",
                },
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*Later*: I ask you again later."},
                "accessory": {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Later"},
                    "action_id": "owner-question-option-2",
                    "value": "2",
                },
            },
        ]

    def test_a_card_without_options_has_no_buttons(self) -> None:
        row = _no_options_row()

        kinds = [block["type"] for block in render_blocks(row)]

        assert kinds == ["section", "section", "section", "context"]

    def test_a_quote_gets_its_own_section_before_the_options(self) -> None:
        blocks = render_blocks(_draft_row())

        assert blocks[2] == {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "> Thanks, alice. The fix ships on Monday."},
        }


class TestLayoutProperties(TestCase):
    def test_layout_properties(self) -> None:
        for name, (row, _golden) in _all_shapes().items():
            with self.subTest(shape=name):
                text, blocks = render_text(row), _blocks(row)
                lines = text.split("\n")
                assert not text.startswith("\n")
                assert not text.endswith("\n")
                assert "\n\n\n" not in text
                assert word_count(text) - word_count(_checked_block(row)) <= 120
                for banned in ("deferred", "Pending question", "typed reply", "What blocks me"):
                    assert banned.lower() not in text.lower(), banned
                assert lines[0].startswith(f"ref: question {row.pk}")
                for constant in ("Or reply in this thread", "If you do not answer", "Tap an option above"):
                    assert constant not in text
                options = [line for line in lines if re.match(r"^\*.+\*( \(recommended\))?: ", line)]
                buttons = _buttons(blocks)
                assert len(options) == len(buttons)
                primaries = [i for i, button in enumerate(buttons) if button.get("style") == "primary"]
                assert primaries == ([0] if "(recommended)" in text else [])
                if options and "(recommended)" in text:
                    assert "(recommended)" in options[0]
                assert _lines_of(blocks) == [line for line in lines if line]
                added = set(re.findall(r"\d+", text)) - set(
                    re.findall(r"\d+", row.question + row.options_json + str(row.evidence))
                )
                assert added <= {str(row.pk)}

    def test_the_largest_card_stays_inside_slack_limits(self) -> None:
        row = _largest_row()

        blocks = _blocks(row)

        assert word_count(render_text(row)) - word_count(_checked_block(row)) <= 120
        assert len(blocks) <= 50
        for block in blocks:
            if block["type"] == "section":
                assert 0 < len(block["text"]["text"]) <= 3000
                if "accessory" in block:
                    assert 0 < len(block["accessory"]["text"]["text"]) <= 75
            else:
                assert all(0 < len(e["text"]) <= 3000 for e in block["elements"])


class TestClosingTheCard(TestCase):
    def test_a_tapped_option_becomes_you_chose_with_its_consequence(self) -> None:
        row = _answered(_card_row(_SAMPLE_QUESTION, _SAMPLE_CARD), "Done")

        message = closed_message(row, answered_line(row))

        assert message.text == (
            f"ref: question {row.pk} \u00b7 architecture\n\n{_SAMPLE_QUESTION}\n{_SAMPLE_WHY}\n\n"
            f"{_CHECKED_BLOCK}\n\nYou chose: Done - I check which setup is installed."
        )
        assert not _buttons(message.blocks)
        assert message.blocks[-1] == {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "You chose: Done - I check which setup is installed."},
        }

    def test_a_typed_answer_that_is_no_option_reads_you_answered(self) -> None:
        row = _answered(_card_row(_SAMPLE_QUESTION, _SAMPLE_CARD), "tomorrow, please")

        assert answered_line(row) == "You answered: tomorrow, please"

    def test_the_quote_stays_on_a_closed_card(self) -> None:
        row = _answered(_draft_row(), "Post it")

        message = closed_message(row, answered_line(row))

        assert "> Thanks, alice. The fix ships on Monday." in message.text
        assert "You chose: Post it - I post the reply as written." in message.text

    def test_the_withheld_root_says_the_question_will_come_back_in_plain_words(self) -> None:
        message = withheld_message()

        assert message.text == "I will ask this again in plain words."
        assert message.blocks == [
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "I will ask this again in plain words."}]}
        ]


class TestTheRePing(TestCase):
    def _asked(self, hours_ago: float) -> tuple[DeferredQuestion, dt.datetime]:
        now = timezone.now()
        row = _card_row(_SAMPLE_QUESTION, _SAMPLE_CARD)
        DeferredQuestion.objects.filter(pk=row.pk).update(created_at=now - dt.timedelta(hours=hours_ago))
        row.refresh_from_db()
        return row, now

    def test_the_bump_names_the_hours_and_both_ways_to_answer(self) -> None:
        row, now = self._asked(1)

        assert bump_text(row, now=now) == (
            "Still waiting for your decision; I asked 1 hour ago. Tap an option above, or reply here."
        )

    def test_the_bump_counts_days_from_48_hours(self) -> None:
        row, now = self._asked(47)
        assert "I asked 47 hours ago" in bump_text(row, now=now)
        row, now = self._asked(72)
        assert "I asked 3 days ago" in bump_text(row, now=now)

    def test_a_question_without_options_only_asks_for_a_reply(self) -> None:
        row = _no_options_row()
        now = timezone.now() + dt.timedelta(hours=2)

        assert bump_text(row, now=now) == "Still waiting for your decision; I asked 2 hours ago. Reply here."


class TestAnOldRowIsCheckedWhereItIsSent(TestCase):
    def test_a_clean_legacy_row_has_no_problems(self) -> None:
        assert shown_problems_for(_legacy_row()) == []

    def test_a_legacy_row_naming_an_internal_profile_is_refused(self) -> None:
        row = legacy_owner_row("Is acme_only the right scope profile?")

        [problem] = shown_problems_for(row)

        assert "acme_only" in problem

    def test_a_card_row_passes_by_construction(self) -> None:
        assert shown_problems_for(_card_row(_SAMPLE_QUESTION, _SAMPLE_CARD)) == []

    def test_a_legacy_question_over_120_words_is_refused(self) -> None:
        row = legacy_owner_row(" ".join(["word"] * 130) + "?")

        assert "words; at most 120" in shown_problems_for(row)[0]

    def test_the_word_deferred_is_refused_in_any_case(self) -> None:
        row = legacy_owner_row("Was the widget Deferred while you were away?")

        assert "Deferred" in shown_problems_for(row)[0]
