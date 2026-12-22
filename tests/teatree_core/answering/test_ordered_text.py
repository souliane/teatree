"""The one text the owner ordered posted, after seeing it, passes the wording screen once, on that merge request."""

import os
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.cli.review.send_routing import route_forge_send
from teatree.core.answering.ordered_text import hold_for_the_owner, ordered_subject, shown_parts, wording_waived
from teatree.core.modelkit.merge_order import on_behalf_order
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.owner_grant_recorder import OwnerMessage, record_owner_message
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from tests._owner_channel import OWNER_SLACK_ID

_DM = "D-OWNER"
_DRAFT_TS = "1765180001.000100"
_MR = "https://gitlab.com/group-a/project/-/merge_requests/42"
QUESTION = "Does this change follow https://example.org/security/policy or only the short guide?"
DRAFT = f"Here is the question I would post on the merge request:\n> {QUESTION}"
ORDER = f"make sure the question on {_MR} is posted fast"


class TestAnOrderedTextPassesTheWordingScreenOnce(TestCase):
    def setUp(self) -> None:
        listed = {PERSONAL_ACTIONS_SETTING: "own_mr_merge,review_publish_live", MODE_SETTING: ""}
        self.enterContext(patch.dict(os.environ, listed))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))
        self.slack = MagicMock()
        self.slack.user_id = OWNER_SLACK_ID
        self.slack.open_dm.return_value = _DM
        self.slack.fetch_message.return_value = {"ts": _DRAFT_TS, "text": DRAFT, "bot_id": "B1"}

    def order(
        self, text: str = ORDER, *, user: str = OWNER_SLACK_ID, channel: str = _DM, thread_ts: str = _DRAFT_TS
    ) -> None:
        message = OwnerMessage(user=user, channel=channel, ts="1765180001.500000", thread_ts=thread_ts, text=text)
        record_owner_message(overlay="acme", backend=self.slack, message=message)

    @staticmethod
    def post(text: str, *, mr: int = 42, action: str = "post_comment") -> str:
        return route_forge_send(repo="group-a/project", mr=mr, action=action, note=text)[1]

    def test_the_question_his_reply_answers_goes_out_as_it_is_once(self) -> None:
        self.order()

        assert self.post(QUESTION) == ""
        assert self.post(QUESTION).startswith("comment check")

    def test_the_lines_he_quotes_in_a_top_level_order_are_the_text_he_ordered(self) -> None:
        self.order(f"{ORDER}\n> {QUESTION}", thread_ts="")

        assert self.post(QUESTION) == ""

    def test_a_top_level_order_that_quotes_nothing_orders_no_text(self) -> None:
        self.order(thread_ts="")

        assert self.post(QUESTION).startswith("comment check")

    def test_without_his_order_the_same_text_is_kept_off_the_surface(self) -> None:
        assert self.post(QUESTION).startswith("comment check")

    def test_the_order_covers_only_its_merge_request_and_its_act(self) -> None:
        self.order()

        assert self.post(QUESTION, mr=43).startswith("comment check")
        assert self.post(QUESTION, action="post_review_nit").startswith("comment check")

    def test_a_one_character_edit_of_the_ordered_text_is_kept_off_the_surface(self) -> None:
        self.order()

        assert self.post(QUESTION.replace("short", "shorn")).startswith("comment check")

    def test_a_text_the_agent_wrote_on_its_own_is_still_screened(self) -> None:
        self.order()

        assert self.post("Please check the permission settings.").startswith("comment check")

    def test_an_ordered_text_carrying_a_credential_is_kept_off_the_surface(self) -> None:
        token_text = f"{QUESTION} glpat-{'Q' * 24}"
        self.slack.fetch_message.return_value = {"ts": _DRAFT_TS, "text": f"> {token_text}"}
        self.enterContext(patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False))
        self.order()

        assert self.post(token_text).startswith("comment check")

    def test_a_colleagues_order_one_outside_his_chat_or_a_message_that_orders_nothing_passes_nothing(self) -> None:
        self.order(user="U-COLLEAGUE")
        self.order(channel="C-SHARED")
        self.order("thanks, looks good")
        self.order(f"make sure nothing is posted on {_MR}")

        assert self.post(QUESTION).startswith("comment check")


class TestWhatAnOrderToPostIs:
    def test_make_sure_orders_a_post_only_on_a_named_merge_request_and_never_negated(self) -> None:
        assert on_behalf_order("make sure the question on !42 is posted fast") is not None
        assert on_behalf_order("make sure the question on 42 is posted fast") is None
        assert on_behalf_order("make sure nothing is posted on !42") is None
        assert on_behalf_order("make sure it is not posted on !42") is None


class TestWhatHeWasShown:
    def test_the_message_its_quoted_lines_and_its_fenced_blocks_are_each_a_text_he_saw(self) -> None:
        message = "Draft:\n&gt; first line\n&gt; second line\n```\nthe fenced text\n```"

        parts = shown_parts(message)

        assert "first line\nsecond line" in parts
        assert "the fenced text\n" in parts
        assert message in parts

    def test_slack_link_markup_and_escapes_read_as_the_text_he_saw(self) -> None:
        shown = ordered_subject(_MR, "post_comment", "see <https://example.org/a|example> &amp; more")

        assert shown == ordered_subject("group-a/project!42", "post_comment", "see https://example.org/a & more")


HIS_WORDS = "make sure the question on 42 is posted fast"
_ORDER_TS = "1765180009"


_WATCHED = frozenset({"group-a/project", "group-b/other"})


class TestHisOrderNamingABareNumberBindsTheOneHeldPost(TestCase):
    def setUp(self) -> None:
        listed = {PERSONAL_ACTIONS_SETTING: "own_mr_merge,review_publish_live", MODE_SETTING: ""}
        self.enterContext(patch.dict(os.environ, listed))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))
        self.watched = self.enterContext(
            patch("teatree.core.overlay_repos.watched_repositories", return_value=_WATCHED)
        )
        self.slack = MagicMock()
        self.slack.user_id = OWNER_SLACK_ID
        self.slack.open_dm.return_value = _DM
        self.slack.post_message.return_value = {"ok": True, "ts": "1765180010.000100"}
        self.slack.get_permalink.return_value = "https://acme.slack.example/archives/D-OWNER/p1765180010000100"
        self.sent = 0

    def say(self, text: str = HIS_WORDS) -> None:
        self.sent += 1
        message = OwnerMessage(
            user=OWNER_SLACK_ID, channel=_DM, ts=f"{_ORDER_TS}.{self.sent:06d}", thread_ts="", text=text
        )
        record_owner_message(overlay="acme", backend=self.slack, message=message)

    @staticmethod
    def post(text: str, *, mr: int = 42, repo: str = "group-a/project") -> str:
        return route_forge_send(repo=repo, mr=mr, action="post_comment", note=text)[1]

    def asked(self) -> list[str]:
        """What was said in reply to their orders, in their threads."""
        return [
            call.kwargs["text"]
            for call in self.slack.post_message.call_args_list
            if str(call.kwargs.get("thread_ts", "")).startswith(f"{_ORDER_TS}.")
        ]

    def test_his_first_order_shows_him_the_held_question_and_binds_nothing(self) -> None:
        assert self.post(QUESTION).startswith("comment check")

        self.say()

        [shown] = self.asked()
        assert "group-a/project!42" in shown
        assert QUESTION in shown
        assert self.post(QUESTION).startswith("comment check")

    def test_the_same_order_after_he_saw_it_sends_the_held_question_once(self) -> None:
        self.post(QUESTION)
        self.say()

        self.say()

        assert len(self.asked()) == 1
        assert self.post(QUESTION) == ""
        assert self.post(QUESTION).startswith("comment check")

    def test_a_held_question_whose_showing_did_not_go_out_is_shown_again_and_not_bound(self) -> None:
        self.post(QUESTION)
        self.slack.post_message.return_value = {"ok": False, "error": "channel_not_found"}
        self.say()
        self.slack.post_message.return_value = {"ok": True, "ts": "1765180010.000100"}

        self.say()

        assert len(self.asked()) == 2
        assert all(QUESTION in line for line in self.asked())
        assert self.post(QUESTION).startswith("comment check")

    def test_a_post_held_in_a_repository_this_instance_does_not_watch_is_never_shown_or_bound(self) -> None:
        self.watched.return_value = frozenset()
        self.post(QUESTION)

        self.say()
        self.say()

        assert all(QUESTION not in line and "group-a/project!42" not in line for line in self.asked())
        assert self.post(QUESTION).startswith("comment check")

    def test_the_same_number_held_in_two_repositories_is_asked_about(self) -> None:
        self.post(QUESTION)
        self.post(QUESTION, repo="group-b/other")

        self.say()
        self.say()

        assert all("group-a/project!42" in line and "group-b/other!42" in line for line in self.asked())
        assert self.post(QUESTION).startswith("comment check")

    def test_a_held_text_carrying_a_credential_is_neither_shown_nor_bound(self) -> None:
        carrying = f"{QUESTION} The token is glpat-{'Q' * 24}."
        hold_for_the_owner(carrying, action="post_comment", target="group-a/project!42")

        self.say()
        self.say()

        assert len(self.asked()) == 2
        assert all("glpat-" not in line and "credential" in line for line in self.asked())
        assert not wording_waived(carrying, action="post_comment", target="group-a/project!42")

    def test_with_no_post_held_there_nothing_binds_and_he_is_asked_which_in_one_line(self) -> None:
        self.post(QUESTION, mr=43)

        self.say()

        [line] = self.asked()
        assert "42" in line
        assert line.count("?") == 1
        assert self.post(QUESTION).startswith("comment check")

    def test_with_two_posts_held_there_nothing_binds_and_he_is_asked_which_in_one_line(self) -> None:
        other = "Is the second permission change here intended?"
        self.post(QUESTION)
        self.post(other)

        self.say()

        [line] = self.asked()
        assert "group-a/project!42" in line
        assert self.post(QUESTION).startswith("comment check")
        assert self.post(other).startswith("comment check")
