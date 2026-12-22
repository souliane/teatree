import pytest
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from tests._intake_kit import BILLINGAPI_ISSUE, colleague_issue, factory_scanner, scan

pytestmark = pytest.mark.usefixtures("factory_scene")


def _poll(intake: IssueIntakeScanner) -> list[ScanSignal]:
    signals = scan(intake)
    persist_agent_actions(dispatch(signals))
    return signals


class TestAnIssueTheFactoryFiledIsStillAdmitted(TestCase):
    def test_one_admission_across_two_polls_through_the_production_scanner(self) -> None:
        issue = {**colleague_issue(71), "title": "factory issue 71", "author": {"username": "factory-bot"}}
        intake = factory_scanner(issue, limit=2)

        first = _poll(intake)
        second = _poll(intake)

        assert [(signal.kind, signal.payload["url"]) for signal in first] == [
            ("issue_intake.admitted", BILLINGAPI_ISSUE.format(71))
        ]
        assert second == []
        assert Ticket.objects.filter(issue_url=BILLINGAPI_ISSUE.format(71)).count() == 1
