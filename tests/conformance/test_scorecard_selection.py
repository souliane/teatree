"""Only the scorecard scanner can declare its audience to the common follow-up selector."""

from teatree.core.colleague_actions import ALL_ACTIONS
from teatree.loop.colleague_selection import declared_colleague_action
from teatree.scorecard.scanner import ScorecardScanner


def test_a_scorecard_declares_its_audience_on_its_type_and_its_name_confers_no_permission() -> None:
    scanner = ScorecardScanner(overlay_name="example")

    class Undeclared:
        name = scanner.name

    assert declared_colleague_action(scanner) is None
    assert declared_colleague_action(Undeclared()) == ALL_ACTIONS
