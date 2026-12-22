"""Smoke cards and writes use the destination and filing policy of the same admin ticket."""

from tests.conformance._src_tree import SRC_DIR, calls, parsed_file


def test_smoke_cards_consult_the_ticket_without_deciding_mode_or_repository() -> None:
    smoke = SRC_DIR / "smoke"
    card = parsed_file(smoke / "smoke_followup.py")
    assert calls(card, "can_file_stuck_ticket")
    for policy in ("stealth", "is_personal", "may_open_an_issue", "unfiled_reason"):
        assert not calls(card, policy)
    assert calls(parsed_file(smoke / "smoke_stuck_ticket.py"), "unfiled_reason")
