# test-path: cross-cutting — incident creation and recovery through the rendered Health view.
import re
from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from teatree.core.factory.access_failure import announce_park, remind_open_failures
from teatree.core.models import LIMIT_PARKED_PREFIX
from teatree.core.notify_types import NotifyOutcome
from tests.teatree_dash.ac_markup import badges
from tests.teatree_dash.live_worker import a_worker_runs
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase


class TestFindingRows(StaffDashboardTestCase):
    def test_provider_waits_stay_out_of_red_and_disappear_after_reset(self) -> None:
        reset = timezone.now() + timedelta(hours=2)
        reason = f"{LIMIT_PARKED_PREFIX}the weekly window"
        with patch("teatree.core.factory.access_failure.notify_user_outcome", return_value=NotifyOutcome(sent=True)):
            announce_park(reason, not_before=reset)

        a_worker_runs()
        route = reverse("dash:health_bands")
        body = self.client.get(route).content.decode()
        row = re.search(r'(<li[^>]*data-variant="issue"[^>]*>)(.*?)</li>', body, re.DOTALL)
        assert row is not None
        assert "the weekly window" in row[2]
        verdict = body.split('id="verdict"', 1)[1].split("</p>", 1)[0]
        assert "Everything is fine" in body
        assert badges(verdict)[0][2] == "ok"
        assert badges(row[2])[0][2] == "info"
        assert "data-ui-attention" not in row[1]

        remind_open_failures(now=reset + timedelta(minutes=1))

        assert "the weekly window" not in self.client.get(route).content.decode()
