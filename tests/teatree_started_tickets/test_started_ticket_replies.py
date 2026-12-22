import pytest
from django.utils import timezone

from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.started_tickets import asks, replies

pytestmark = pytest.mark.django_db


def _card(ticket: Ticket, anchor_pk: int) -> DeferredQuestion:
    return asks.record_ask(
        ticket, asks.AskKind.HALT, anchor_pk=anchor_pk, problem="the review found a defect", now=timezone.now()
    )


def _answered_card(text: str, *, earlier: str = "") -> DeferredQuestion:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, short_description="The widget rollout plan"
    )
    if earlier:
        assert _card(ticket, 1).apply_answer(earlier, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    answered = _card(ticket, 2).apply_answer(text, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    assert answered is not None
    return answered


class TestAReplyThatNegatesAnOption:
    @pytest.mark.parametrize(
        "text",
        [
            "do not investigate",
            "don't investigate",
            "don\u2019t investigate",
            "never investigate this one",
            "please do not just investigate",
        ],
    )
    def test_it_picks_nothing_even_when_an_earlier_answer_named_it(self, text: str) -> None:
        assert replies.named_answer(_answered_card(text, earlier="investigate")) is None

    @pytest.mark.parametrize(
        ("text", "picked"),
        [
            ("do not investigate, rework", asks.Answer.REWORK),
            ("rework, not investigate", asks.Answer.REWORK),
            ("don't rework it, investigate it", asks.Answer.INVESTIGATE),
            ("no, investigate", asks.Answer.INVESTIGATE),
            ("do not ignore it, investigate", asks.Answer.INVESTIGATE),
            ("investigate it", asks.Answer.INVESTIGATE),
        ],
    )
    def test_the_option_it_still_names_is_picked(self, text: str, picked: asks.Answer) -> None:
        assert replies.named_answer(_answered_card(text)) is picked

    def test_a_reply_naming_no_option_still_repeats_the_earlier_answer(self) -> None:
        card = _answered_card("please read my earlier answer first", earlier="investigate")

        assert replies.named_answer(card) is asks.Answer.INVESTIGATE


class TestTheOptionAReplyStatesByItself:
    @pytest.mark.parametrize(
        ("text", "stated"),
        [
            ("do not investigate, rework", asks.Answer.REWORK),
            ("don't rework it, investigate it", asks.Answer.INVESTIGATE),
            ("do not investigate", None),
            ("maybe rework or investigate", None),
        ],
    )
    def test_a_negated_option_is_not_stated(self, text: str, stated: asks.Answer | None) -> None:
        assert replies.stated_answer(text) is stated
