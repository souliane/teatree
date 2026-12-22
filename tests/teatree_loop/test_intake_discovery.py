from unittest.mock import MagicMock

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.loop.scanners.base import ScannerError
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from tests._intake_kit import BILLINGAPI, FACTORY_BOT, OVERLAY, colleague_issue, scan_registered
from tests._label_events_kit import registry

pytestmark = pytest.mark.usefixtures("factory_scene")

PRODUCT = "example-group/example-product"
TRACKER = "example-group/tracker"


class TestProjectDiscovery(TestCase):
    def setUp(self) -> None:
        registry("owner")
        self.host = MagicMock(spec=CodeHostBackend)
        self.intake = IssueIntakeScanner(
            host=self.host, overlay_name=OVERLAY, repo_slugs=(BILLINGAPI, PRODUCT, TRACKER), readback_enabled=False
        )
        self.issue = colleague_issue(77)

    def test_the_issue_assigned_to_the_factory_is_claimed(self) -> None:
        self.host.list_my_assigned_issues.return_value = [self.issue]

        assert [signal.payload["url"] for signal in scan_registered(self.intake)] == [self.issue["web_url"]]

    def test_an_issue_the_factory_account_filed_and_nobody_assigned_is_not_claimed(self) -> None:
        self.issue.update(assignees=[], author={"username": FACTORY_BOT}, labels=["backend"])
        self.host.list_my_assigned_issues.return_value = []

        assert scan_registered(self.intake) == []

    def test_an_unreadable_listing_reports_unknown(self) -> None:
        self.host.list_my_assigned_issues.side_effect = RuntimeError("unreadable")

        with pytest.raises(ScannerError, match="UNKNOWN"):
            scan_registered(self.intake)
