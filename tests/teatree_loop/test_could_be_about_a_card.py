"""Whether a reply could answer a card is decided in ``question_binding.could_be_about_a_card``, with no model read."""

from django.test import TestCase

from teatree.core.models import PendingChatInjection
from teatree.loop.question_binding import could_be_about_a_card
from tests._owner_channel import OWNER_SLACK_ID
from tests._thread_card_kit import Backend, open_card, owner_event


def _is_open(reply: PendingChatInjection | None, _backend: Backend) -> bool:
    assert reply is not None
    return could_be_about_a_card(reply)


class TestAReplyMayBeAboutACard(TestCase):
    def setUp(self) -> None:
        self.backend = Backend(user_id=OWNER_SLACK_ID)

    def test_a_reply_in_the_thread_of_a_pending_card_has_an_open_card(self) -> None:
        open_card("336.1")

        assert _is_open(owner_event(self.backend, ts="336.2", root="336.1"), self.backend)

    def test_a_reply_in_a_thread_with_no_card_has_none(self) -> None:
        assert not _is_open(owner_event(self.backend, ts="400.2", root="400.1"), self.backend)

    def test_a_reply_under_a_card_already_answered_still_goes_to_the_card_path_which_says_it_is_closed(self) -> None:
        card = open_card("336.1")
        card.apply_answer("Approve", resolved_via="test")

        assert _is_open(owner_event(self.backend, ts="336.2", root="336.1"), self.backend)

    def test_a_top_level_message_with_one_pending_card_in_the_channel_has_an_open_card(self) -> None:
        open_card("336.1")

        assert _is_open(owner_event(self.backend, ts="337.1", root="", text="approve"), self.backend)

    def test_a_top_level_message_with_no_pending_card_has_none(self) -> None:
        assert not _is_open(owner_event(self.backend, ts="337.1", root="", text="how is it going?"), self.backend)

    def test_a_reply_that_names_a_card_by_id_has_an_open_card_even_when_it_is_closed(self) -> None:
        assert _is_open(owner_event(self.backend, ts="337.1", root="", text="#99 approve"), self.backend)

    def test_a_row_a_crashed_cycle_left_claimed_as_a_card_answer_is_retried_by_the_card_path(self) -> None:
        reply = owner_event(self.backend, ts="337.1", root="", text="how is it going?")
        assert reply is not None
        reply.mark_loop_replied(PendingChatInjection.AnswerKind.QUESTION_REPLY)
        reply.refresh_from_db()

        assert could_be_about_a_card(reply)
