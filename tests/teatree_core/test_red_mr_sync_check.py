from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import RedMrFixAttempt, Ticket
from teatree.core.models.plan_decision import OWN_MR_FIX_ROUND_MARKER
from teatree.core.models.ticket_scheduling import PLANNING_HANDOFF_KEY
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.loop.dispatch_tables import DispatchAction
from teatree.loop.persistence import _handle_debug
from tests._fake_gitlab_merge_request import FakeMergeRequest
from tests._stranded_fixtures import OpenMergeRequest

_CLIENT_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/47"
# The forge still names the head the scan saw, so no fix is superseded.
_SCANNED_HEAD = "a" * 40


def _dispatch(url: str, *, kind: str = RedMrFixAttempt.Kind.REVIEW_FINDINGS, overlay: str = "t3-teatree") -> str:
    Ticket.objects.get_or_create(issue_url=url, defaults={"overlay": overlay, "role": Ticket.Role.AUTHOR})
    payload = {"pr_url": url, "fix_kind": kind, "head_sha": _SCANNED_HEAD, "overlay": overlay}
    with (
        patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None),
        OpenMergeRequest(head=_SCANNED_HEAD).served(),
        patch.object(
            GitLabMergeRequest, "for_url", lambda merge_request_url: FakeMergeRequest(merge_request_url, threads=[])
        ),
    ):
        _handle_debug(DispatchAction(kind="agent", zone="t3:debug", detail="review findings", payload=payload))
    return str(Ticket.objects.get(issue_url=url).extra[PLANNING_HANDOFF_KEY]["reason"])


class TestFactoryMergeRequestRepairPrompt(TestCase):
    _FACTORY_MR = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/{}"

    def test_ci_red_and_merge_conflict_keep_the_repair_text_without_sync_advice(self) -> None:
        core = {
            RedMrFixAttempt.Kind.CI_RED: "Auto-scheduled red-MR fix — debug ",
            RedMrFixAttempt.Kind.MERGE_CONFLICT: "Auto-scheduled merge-conflict fix — resolve ",
        }
        for iid, (kind, prefix) in enumerate(core.items(), start=1):
            with self.subTest(kind=kind):
                url = self._FACTORY_MR.format(iid)
                reason = _dispatch(url, kind=kind, overlay="t3-teatree")

                assert prefix + url in reason
                assert "vendor/teatree.lock" not in reason
                assert "core syncs" not in reason
                assert "report the MR superseded" not in reason
                if kind == RedMrFixAttempt.Kind.MERGE_CONFLICT:
                    assert "never by rebasing" in reason
                    assert "PR head: verified at " + "a" * 40 in reason

    def test_review_findings_on_a_factory_merge_request_keep_the_core_text(self) -> None:
        reason = _dispatch(self._FACTORY_MR.format(3), overlay="t3-teatree")

        assert "vendor/teatree.lock" not in reason
        assert "Never answer a finding on our own MR with another comment" in reason

    def test_a_red_merge_request_of_another_repository_keeps_the_core_text(self) -> None:
        reason = _dispatch(_CLIENT_MR, kind=RedMrFixAttempt.Kind.CI_RED)

        assert reason == f"{OWN_MR_FIX_ROUND_MARKER} Auto-scheduled red-MR fix — debug {_CLIENT_MR}"
