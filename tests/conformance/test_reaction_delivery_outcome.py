"""Both consumers interpret a reaction response through the same delivery outcome."""

from unittest.mock import Mock, patch

from teatree.core.on_behalf_egress import EgressKind, EgressOutcome, observe_on_behalf_egress
from teatree.core.publishing.egress_observer import report_egress
from teatree.core.publishing.own_message_egress import OwnReaction
from teatree.loop.review_done_reactions import settle_reaction_claim


def test_reporting_and_settlement_use_the_same_wire_outcome() -> None:
    response = {"error": "unavailable"}
    observed = Mock()
    with (
        patch.object(EgressOutcome, "from_response", return_value=EgressOutcome.POSTED) as classify,
        patch("teatree.loop.review_done_reactions.record_reaction_claim") as record,
        observe_on_behalf_egress(observed),
    ):
        report_egress("target", "review", EgressKind.REACTION, response)
        placed_or_present = settle_reaction_claim(Mock(), response, OwnReaction("channel", "1.1", "eyes"))

    assert observed.call_args.args[0].outcome is EgressOutcome.POSTED
    assert placed_or_present is True
    record.assert_called_once()
    assert [call.args for call in classify.call_args_list] == [(EgressKind.REACTION, response)] * 2


def test_settlement_returns_false_for_a_refused_reaction() -> None:
    assert settle_reaction_claim(Mock(), {"error": "unavailable"}, OwnReaction("channel", "1.1", "eyes")) is False
