import logging
from unittest.mock import create_autospec, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend, PrOpenState
from teatree.core.gates.critic_gate import record_returned_critic_verdict
from teatree.core.gates.merge_quality_gate import MergeQualityVerdictError, _assert_nit_receipts
from teatree.core.modelkit.forge_readability import HEAD_SHA_UNREADABLE
from teatree.core.models import ConfigSetting, CriticDispatch, CriticVerdict, Mode, ModeOverride, PullRequest, Ticket
from teatree.core.models.review_target import ReviewTarget
from teatree.core.models.review_verdict import Finding
from teatree.core.review.nit_lane import NitPoint
from teatree.core.review.nit_publish import has_nit_receipts, publish_review_nits_with_recovery
from tests._second_opinion_kit import second_opinion_allows

HEAD = "a" * 40
PR_URL = "https://github.com/example/project/pull/9"
POINT = NitPoint("app.py", 1, "Rename helper")


class TestNitHead(TestCase):
    def setUp(self) -> None:
        Mode.objects.update_or_create(name="present", defaults={"entries": {}, "allowed_actions": ["*"]})
        ModeOverride.objects.set_override("present", reason="allow the fake forge in this test")
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["example/project"])
        self.ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(
            ticket=self.ticket, overlay="t3-teatree", url=PR_URL, repo="example/project", iid="9"
        )
        self.dispatch = CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=HEAD, contract="c")
        self.host = create_autospec(CodeHostBackend, instance=True)
        self.enterContext(patch("teatree.hooks._repo_visibility.slug_visibility", return_value="PRIVATE"))
        provider = self.enterContext(patch("teatree.core.review.nit_publish.get_backend_provider"))
        provider.return_value.get_code_host_for_url.return_value = self.host
        self.target = ReviewTarget("example/project", 9, HEAD, HEAD)
        self.findings = [Finding("nit", POINT.summary, POINT.file, POINT.line, kind="nit")]
        self.result = {
            "critic_verdict": {
                "grader_identity": "cold-reviewer-9",
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": "tests/test_app.py::test_behavior"},
                    {
                        "slug": "cleanliness",
                        "status": "pass",
                        "citation": "app.py:1",
                        "points": [{"kind": "nit", "summary": POINT.summary, "file": POINT.file, "line": POINT.line}],
                    },
                ],
            }
        }

    def publication(self) -> dict[str, str]:
        self.ticket.refresh_from_db()
        return self.ticket.extra["nit_publication"][HEAD]

    def test_critic_defers_an_unreadable_head_without_losing_its_verdict(self) -> None:
        for live in (HEAD_SHA_UNREADABLE, "", "  "):
            with self.subTest(live=repr(live)):
                self.host.fetch_live_head_sha.return_value = live
                assert record_returned_critic_verdict(self.dispatch.task, self.result) == ""
                assert CriticVerdict.objects.filter(ticket=self.ticket, head_sha=HEAD).count() == 1
                assert self.publication()["status"] == "failed"
                assert "could not be read" in self.publication()["error"]
                self.host.submit_pr_review.assert_not_called()

    def test_review_defers_an_unreadable_head(self) -> None:
        for live in (HEAD_SHA_UNREADABLE, "", "  "):
            with self.subTest(live=repr(live)):
                self.host.fetch_live_head_sha.return_value = live
                assert publish_review_nits_with_recovery(self.ticket, self.target.head_sha, self.findings) == ""
                assert self.publication()["status"] == "failed"
                assert "could not be read" in self.publication()["error"]
                self.host.submit_pr_review.assert_not_called()

    def test_an_unreadable_head_logs_the_deferral_warning_from_both_recorders(self) -> None:
        self.host.fetch_live_head_sha.return_value = HEAD_SHA_UNREADABLE
        deferral = (
            f"NIT publication for ticket {self.ticket.pk} at {HEAD}"
            " deferred; the merge gate retries it: NIT review head could not be read from the forge"
        )
        with self.assertLogs("teatree.core.gates.critic_gate", level=logging.WARNING) as critic_logs:
            record_returned_critic_verdict(self.dispatch.task, self.result)
        with self.assertLogs("teatree.core.review.nit_publish", level=logging.WARNING) as review_logs:
            publish_review_nits_with_recovery(self.ticket, self.target.head_sha, self.findings)
        assert critic_logs.output == [f"WARNING:teatree.core.gates.critic_gate:{deferral}"]
        assert review_logs.output == [f"WARNING:teatree.core.review.nit_publish:{deferral}"]

    def test_a_real_head_move_keeps_the_critic_verdict_and_is_a_refusal_for_the_review_recorder(self) -> None:
        self.host.fetch_live_head_sha.return_value = "b" * 40
        with self.assertLogs("teatree.core.gates.critic_gate", level=logging.WARNING) as critic_logs:
            assert record_returned_critic_verdict(self.dispatch.task, self.result) == ""
        assert "NIT review head moved before publication" in critic_logs.output[0]
        assert CriticVerdict.objects.filter(ticket=self.ticket, head_sha=HEAD).count() == 1
        assert (
            publish_review_nits_with_recovery(self.ticket, self.target.head_sha, self.findings)
            == "review NIT publication refused: NIT review head moved before publication"
        )
        assert self.publication()["status"] == "failed"
        self.host.submit_pr_review.assert_not_called()

    def test_merge_retries_after_an_outage_and_requires_read_back_receipts(self) -> None:
        self.host.fetch_live_head_sha.return_value = HEAD_SHA_UNREADABLE
        assert record_returned_critic_verdict(self.dispatch.task, self.result) == ""
        verdict = CriticVerdict.objects.get(ticket=self.ticket, head_sha=HEAD)
        self.ticket.refresh_from_db()
        with pytest.raises(MergeQualityVerdictError, match="could not be read"):
            _assert_nit_receipts(self.ticket, HEAD, verdict)
        assert not has_nit_receipts(self.ticket, PR_URL, HEAD, (POINT,))
        self.host.fetch_live_head_sha.return_value = HEAD
        self.host.get_pr_open_state.return_value = PrOpenState.OPEN
        self.host.current_user.return_value = "reviewer"
        self.host.get_pr_author.return_value = "reviewer"
        with second_opinion_allows():
            _assert_nit_receipts(self.ticket, HEAD, verdict)
        assert self.publication()["status"] == "published"
        assert has_nit_receipts(self.ticket, PR_URL, HEAD, (POINT,))
        self.host.submit_pr_review.assert_not_called()
        self.host.create_issue.assert_not_called()
        self.host.fetch_live_head_sha.reset_mock()
        _assert_nit_receipts(self.ticket, HEAD, verdict)
        self.host.fetch_live_head_sha.assert_not_called()

    def test_a_review_without_nits_reads_no_head_and_writes_no_marker(self) -> None:
        assert publish_review_nits_with_recovery(self.ticket, self.target.head_sha, []) == ""
        self.host.fetch_live_head_sha.assert_not_called()
        self.ticket.refresh_from_db()
        assert "nit_publication" not in self.ticket.extra
