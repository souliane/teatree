"""A receipt tells its sender how the input reached the model, and nothing for an input that never did."""

from teatree.agents.live_receipt import ControlOutcome, ControlReceipt, DeliveryChannel, RejectCode


def test_an_accepted_receipt_names_its_delivery_channel() -> None:
    receipt = ControlReceipt("c1", 7, ControlOutcome.ACCEPTED_CURRENT_TURN, channel=DeliveryChannel.TURN_END)

    assert receipt.as_payload()["channel"] == "turn_end"


def test_a_rejected_receipt_names_no_channel() -> None:
    assert ControlReceipt.rejected("c1", 7, RejectCode.TURN_ENDED).as_payload()["channel"] is None
