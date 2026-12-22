"""The exhibit of a card goes out once, as a reply in the card's own thread."""

import dataclasses
from dataclasses import dataclass, field
from typing import cast
from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import DeferredQuestion
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.core.owner_dm import admin_post_contract
from teatree.core.owner_dm.question_exhibit import exhibit_blocks
from teatree.types import RawAPIDict
from tests._owner_channel import OWNER_CARD

QUESTION = "Post this update?"
LONG_LINE = "one sentence that keeps going well past the ninety character wrap the chat transport applies "
EXHIBIT = (LONG_LINE * 3).strip() + "\n\n" + (LONG_LINE * 2).strip()
CI_DIFF = "diff --git a/.gitlab-ci.yml b/.gitlab-ci.yml\nindex 1a2b3c4..5d6e7f8 100644\n+image: ${CI_IMAGE}"


@dataclass
class _Slack:
    posts: list[dict[str, object]] = field(default_factory=list)

    def open_dm(self, user_id: str) -> str:
        return "D1"

    def post_message(
        self, *, channel: str, text: str, thread_ts: str = "", blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict:
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts, "blocks": blocks})
        return {"ok": True, "ts": f"100.{len(self.posts)}"}


class _CheckedSlack(_Slack):
    """The fake chat behind the check the real transport runs on every admin message."""

    def post_message(
        self, *, channel: str, text: str, thread_ts: str = "", blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict:
        message = admin_post_contract.AdminMessage(channel=channel, text=text, thread_ts=thread_ts, blocks=blocks)
        admin_post_contract.check(message)
        return super().post_message(channel=channel, text=text, thread_ts=thread_ts, blocks=blocks)


def _record(exhibit: str) -> DeferredQuestion:
    card = dataclasses.replace(OWNER_CARD, exhibit=exhibit)
    return DeferredQuestion.record(QUESTION, card=card, composed=True)


class TestACardExhibitIsPostedOnceUnderTheCard(TestCase):
    def test_the_exhibit_is_a_reply_in_the_card_thread_with_its_text_in_blocks(self) -> None:
        row = _record(EXHIBIT)
        slack = _Slack()

        drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=slack)

        row.refresh_from_db()
        reply = slack.posts[1]
        assert (len(slack.posts), reply["channel"], reply["thread_ts"]) == (2, slack.posts[0]["channel"], row.slack_ts)
        assert any(block.get("text", {}).get("text") == EXHIBIT for block in cast("list[RawAPIDict]", reply["blocks"]))

    def test_a_diff_reaches_the_admin_quoted_so_it_is_not_read_as_prose(self) -> None:
        _record(CI_DIFF)
        slack = _CheckedSlack()
        admin_post_contract.reset_recent_posts()

        with patch.object(admin_post_contract, "admin_bound", return_value=True):
            drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=slack)

        assert len(slack.posts) == 2
        quoted = "\n".join(f">{line}" for line in CI_DIFF.split("\n"))
        assert any(
            block.get("text", {}).get("text") == quoted for block in cast("list[RawAPIDict]", slack.posts[1]["blocks"])
        )

    def test_a_second_pass_posts_no_second_exhibit(self) -> None:
        _record(EXHIBIT)
        slack = _Slack()

        drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=slack)
        drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=slack)

        assert len(slack.posts) == 2

    def test_a_card_without_an_exhibit_posts_only_the_card(self) -> None:
        _record("")
        slack = _Slack()

        drain_unmirrored_deferred_questions(user_id="U0OWNER", backend=slack)

        assert len(slack.posts) == 1


def _sections(exhibit: str) -> list[str]:
    return [
        str(cast("RawAPIDict", block["text"])["text"])
        for block in exhibit_blocks(_record(exhibit))
        if block["type"] == "section"
    ]


class TestAnExhibitFitsSlacksSections(TestCase):
    def test_paragraphs_too_long_to_share_a_block_each_get_their_own(self) -> None:
        paragraph = ("word " * 400).strip()
        exhibit = "\n\n".join([paragraph] * 5)

        sections = _sections(exhibit)

        assert len(sections) == 5
        assert "\n\n".join(sections) == exhibit

    def test_a_paragraph_over_the_section_limit_is_cut_and_loses_no_character(self) -> None:
        exhibit = "x" * 7000

        sections = _sections(exhibit)

        assert max(map(len, sections)) <= 3000
        assert "".join(sections) == exhibit

    def test_a_quoted_line_over_the_section_limit_stays_quoted_in_every_section(self) -> None:
        exhibit = "+" + "x" * 3100 + " <your name>"

        sections = _sections(exhibit)

        assert len(sections) == 2
        assert max(map(len, sections)) <= 3000
        assert [admin_post_contract.text_problems(section) for section in sections] == [[], []]

    def test_extra_blank_lines_between_paragraphs_are_kept(self) -> None:
        assert _sections("one\n\n\n\ntwo") == ["one\n\n\n\ntwo"]
