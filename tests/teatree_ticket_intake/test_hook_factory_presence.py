from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.overlay_loader import get_overlay
from teatree.loop.domain_jobs import _global_dispatch_jobs, jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.factory_presence import FactoryPresenceScanner
from tests._label_events_kit import registry
from tests._source_activity_kit import factory_logins_declared

pytestmark = pytest.mark.usefixtures("factory_scene")

_ISSUE_URL = "https://gitlab.com/example-group/tooling/billingapi/-/issues/4"
_OWNER = "alex.doe"
_FACTORY_BOT = "factory-bot"
_HELD_BY_A_COLLEAGUE = {
    "web_url": _ISSUE_URL,
    "title": "issue 4",
    "state": "opened",
    "created_at": "2026-10-04T00:00:00Z",
    "author": {"username": "colleague"},
    "labels": ["backend"],
    "assignees": [{"username": "colleague"}],
}


def _presence_jobs(jobs: list) -> list:
    return [job for job in jobs if isinstance(job.scanner, FactoryPresenceScanner)]


class TestTheDispatchTickKeepsTheFactoryPresenceLabels(TestCase):
    def test_the_sync_is_added_once_for_the_overlay_that_owns_it_after_core_scanners(self) -> None:
        jobs = _global_dispatch_jobs()

        assert [job.overlay for job in _presence_jobs(jobs)] == [FACTORY_OVERLAY]
        assert isinstance(jobs[-1].scanner, FactoryPresenceScanner)

    def test_the_dispatch_domain_carries_it_exactly_once(self) -> None:
        assert len(_presence_jobs(jobs_for_domain(Domain.DISPATCH))) == 1

    def test_without_the_hook_the_dispatch_set_is_core_only(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "dispatch_scanners", None):
            assert _presence_jobs(_global_dispatch_jobs()) == []


def _claimed(overlay: str) -> set[str]:
    host = MagicMock(spec=CodeHostBackend)
    host.list_my_assigned_issues.return_value = [_HELD_BY_A_COLLEAGUE]
    scanner = IssueIntakeScanner(host=host, overlay_name=overlay, readback_enabled=False, can_claim=True)
    claim = SimpleNamespace(sha="0" * 40, instance_id="box", lineage="a" * 32)
    registry(_OWNER)
    with (
        patch("teatree.core.fleet.wire.heartbeat_inflight_claims"),
        patch("teatree.core.fleet.wire.acquire_issue_claim", return_value=claim),
        patch("teatree.core.agent_admission.agent_admission_denied_reason", return_value=None),
        patch.object(get_overlay(FACTORY_OVERLAY).config, "factory_instance_name", "vm-box"),
        factory_logins_declared({"gitlab.com": [_FACTORY_BOT]}),
    ):
        return {signal.payload["url"] for signal in scanner.scan()}


class TestIntakeLeavesAnIssueAnotherPersonHoldsToThem(TestCase):
    def test_the_overlay_never_takes_an_issue_a_colleague_holds(self) -> None:
        assert _claimed(FACTORY_OVERLAY) == set()
