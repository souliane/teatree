# test-path: cross-cutting — an ops command run through call_command; its imports are the core rows it seeds.
import json
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import ImplementedIssueMarker, Task, Ticket, UnclaimedIntakeCandidate
from teatree.core.models.implemented_issue_marker import NEEDS_TRIAGE_LABEL
from teatree.core.overlay_loader import get_overlay
from teatree.ops.models.intake_refusal_notice import IntakeRefusalNotice
from tests._followup_forge_kit import TRACKER
from tests._intake_kit import BILLINGAPI_ISSUE, FACTORY_BOT, OVERLAY, colleague_issue
from tests._source_activity_kit import factory_logins_declared

pytestmark = pytest.mark.usefixtures("factory_scene")

_UNROUTED = f"https://gitlab.com/{TRACKER}/-/issues/63"
_FORGE_WRITES = ("create_", "close_", "edit_", "post_", "update_", "merge_", "submit_", "react", "delete_")


def _preview(*issues: dict) -> tuple[list[dict], MagicMock]:
    host = MagicMock(spec=CodeHostBackend)
    host.list_my_assigned_issues.return_value = list(issues)
    overlay = get_overlay(OVERLAY)
    backend = OverlayBackends(
        name=OVERLAY, hosts=(host,), messaging=None, ready_labels=(), identities=("alice",), overlay=overlay
    )
    out = StringIO()
    with (
        patch("teatree.loop.issue_intake_build.iter_overlay_backends", return_value=[backend]),
        factory_logins_declared({"gitlab.com": [FACTORY_BOT]}),
    ):
        call_command("intake_skipped", "preview", stdout=out)
    return json.loads(out.getvalue()), host


class TestThePreviewListsWhatIntakeWouldTakeAndWritesNothing(TestCase):
    def test_each_assigned_issue_is_listed_with_the_decision_and_nothing_is_claimed(self) -> None:
        wanted = colleague_issue(61)
        triage = {**colleague_issue(62), "labels": [NEEDS_TRIAGE_LABEL]}
        unrouted = {**colleague_issue(63), "web_url": _UNROUTED}

        rows, host = _preview(wanted, triage, unrouted)

        assert [(row["url"], row["takes"], row["decision"]) for row in rows] == [
            (BILLINGAPI_ISSUE.format(61), True, "act_assigned"),
            (BILLINGAPI_ISSUE.format(62), False, "ignore_needs_triage"),
            (_UNROUTED, False, "refused_by_overlay"),
        ]
        assert not IntakeRefusalNotice.objects.exists()
        assert not ImplementedIssueMarker.objects.exists()
        assert not UnclaimedIntakeCandidate.objects.exists()
        assert not Ticket.objects.exists()
        assert not Task.objects.exists()
        assert not [name for name, _args, _kwargs in host.method_calls if name.startswith(_FORGE_WRITES)]
