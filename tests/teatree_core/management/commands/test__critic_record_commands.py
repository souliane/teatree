import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import TestCase
from django_tasks_db.models import DBTaskResult

from teatree.core.backend_protocols import PrOpenState
from teatree.core.gates import privacy_gate
from teatree.core.gates.critic_gate import CriticRecorder, record_returned_critic_verdict
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import CriticVerdict, PullRequest, Session, Task, TaskAttempt, Ticket
from teatree.core.models.critic_dispatch import CriticDispatch
from teatree.core.review.nit_lane import NitLaneError, NitPoint, NitReceipt
from teatree.core.review.nit_publish import has_nit_receipts
from teatree.quality.duplicate_definitions import DuplicateDefinition
from teatree.quality.kill_matrix import KillMatrix, KillRow
from teatree.quality.review_evidence import ReviewEvidence, ReviewEvidenceError


class TestCriticRecordCommand(TestCase):
    def test_hand_critic_uses_the_factory_recording_path(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        head = "a" * 40
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=head, contract="c")
        assert dispatch is not None
        envelope = {
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": "tests/test_example.py::test_behavior"},
                    {"slug": "cleanliness", "status": "pass", "citation": "src/example.py:8"},
                ],
            }
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "verdict.json"
            path.write_text(json.dumps(envelope))
            receipt = call_command("ticket", "critic-record", str(ticket.pk), head, str(path))

        dispatch.refresh_from_db()
        verdict = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=head)
        assert verdict is not None
        assert dispatch.state == CriticDispatch.State.RESOLVED
        assert isinstance(receipt, dict)
        assert receipt["verdict_id"] == verdict.pk

    def test_existing_verdict_reports_no_new_record_and_json_receipt(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        head = "a" * 40
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=head, contract="c")
        assert dispatch is not None
        envelope = {
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": "tests/x.py:8"},
                    {"slug": "cleanliness", "status": "pass", "citation": "src/x.py:8"},
                ],
            }
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "verdict.json"
            path.write_text(json.dumps(envelope))
            first = call_command("ticket", "critic-record", str(ticket.pk), head, str(path))
            output = StringIO()
            second = call_command("ticket", "critic-record", str(ticket.pk), head, str(path), "--json", stdout=output)
        assert isinstance(first, dict)
        assert isinstance(second, dict)
        assert first["recorded"] is True
        assert second["recorded"] is False
        assert second["existing"] is True
        assert "already covers this head" in second["error"]
        assert json.loads(output.getvalue()) == second
        assert CriticVerdict.objects.filter(ticket=ticket, transition="merge", head_sha=head).count() == 1

    def test_hand_critic_publishes_nits_and_returns_the_recorded_receipt(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        head = "a" * 40
        pr_url = "https://github.com/souliane/teatree/pull/4040"
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=pr_url, repo="souliane/teatree", iid="4040")
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=head, contract="c")
        assert dispatch is not None
        point = NitPoint("src/example.py", 8, "Rename helper")
        envelope = {
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": "tests/example.py::test_behavior"},
                    {
                        "slug": "cleanliness",
                        "status": "pass",
                        "citation": "src/example.py:8",
                        "points": [{"kind": "nit", "summary": point.summary, "file": point.file, "line": point.line}],
                    },
                ],
            }
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "verdict.json"
            path.write_text(json.dumps(envelope))
            with (
                patch.object(privacy_gate, "overlay_privacy_rules", return_value=([], [])),
                patch.object(privacy_gate, "_registered_overlay_rules_union", return_value=([], [])),
                patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
                patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
                patch(
                    "teatree.core.review.nit_publish.track_nits",
                    return_value=NitReceipt(("thread-1",), head),
                ),
            ):
                provider.return_value.get_code_host_for_url.return_value = object()
                receipt = call_command("ticket", "critic-record", str(ticket.pk), head, str(path))
        assert isinstance(receipt, dict)
        assert receipt["recorded"] is True
        ticket.refresh_from_db()
        assert has_nit_receipts(ticket, pr_url, head, (point,))


class TestNoDispatchCriticRecord(TestCase):
    def setUp(self) -> None:
        self.head = "a" * 40
        self.ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.TESTED,
            issue_url="https://github.com/example/project/issues/17",
        )
        self.pr = PullRequest.objects.create(
            ticket=self.ticket,
            overlay="t3-teatree",
            repo="example/project",
            iid="18",
            url="https://github.com/example/project/pull/18",
        )
        self.query = Mock()
        self.query.backend.get_pr_open_state.return_value = PrOpenState.OPEN
        self.query.live_head_read.return_value = LiveHeadRead(sha=self.head, unreadable=False)
        self.forge = self.enterContext(
            patch(
                "teatree.core.merge.ci_rollup.CodeHostQuery.for_ref",
                return_value=self.query,
            )
        )
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory) / "returned.json"

    @staticmethod
    def envelope() -> dict:
        return {
            "critic_verdict": {
                "grader_identity": "codex-cold-critic",
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": "tests/test_example.py::test_behavior"},
                    {"slug": "cleanliness", "status": "pass", "citation": "src/example.py:8"},
                ],
            }
        }

    def record(self, envelope: dict | None = None, *, head: str | None = None) -> dict:
        self.path.write_text(json.dumps(envelope if envelope is not None else self.envelope()))
        with self.captureOnCommitCallbacks(execute=True):
            result = call_command("ticket", "critic-record", str(self.ticket.pk), head or self.head, str(self.path))
        assert isinstance(result, dict)
        return result

    def counts(self) -> tuple[int, int, int, int, int]:
        return (
            Task.objects.count(),
            TaskAttempt.objects.count(),
            Session.objects.count(),
            DBTaskResult.objects.count(),
            CriticDispatch.objects.count(),
        )

    def test_owned_current_hand_review_records_without_factory_or_operational_work(self) -> None:
        before = self.counts()
        original_extra = dict(self.ticket.extra)
        receipt = self.record()
        assert receipt["recorded"] is True, receipt
        verdict = CriticVerdict.objects.latest_for(ticket=self.ticket, transition="merge", head_sha=self.head)
        assert verdict is not None
        assert receipt["verdict_id"] == verdict.pk
        assert verdict.grader_identity == "codex-cold-critic"
        assert {item.slug for item in verdict.item_verdicts()} == {"test_value", "cleanliness"}
        assert self.counts() == before
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.TESTED
        assert self.ticket.extra == original_extra
        second = self.record()
        assert second["recorded"] is False
        assert second["existing"] is True
        assert CriticVerdict.objects.filter(ticket=self.ticket, transition="merge", head_sha=self.head).count() == 1
        assert self.counts() == before

    def test_moved_unreadable_or_abbreviated_head_never_records(self) -> None:
        before = self.counts()
        for live, claimed in [
            (LiveHeadRead(sha="b" * 40, unreadable=False), self.head),
            (LiveHeadRead(sha="", unreadable=True), self.head),
            (LiveHeadRead(sha=self.head, unreadable=False), self.head[:7]),
        ]:
            with self.subTest(live=live, claimed=claimed):
                self.query.live_head_read.return_value = live
                assert self.record(head=claimed)["recorded"] is False
        assert not CriticVerdict.objects.filter(ticket=self.ticket).exists()
        assert self.counts() == before

    def test_invalid_full_worker_envelopes_never_record(self) -> None:
        before = self.counts()
        invalid = []
        maker = self.envelope()
        maker["critic_verdict"]["grader_identity"] = "coding-agent"
        invalid.append(maker)
        unread = self.envelope()
        unread["summary"] = "could not read the diff"
        invalid.append(unread)
        omitted = self.envelope()
        omitted["critic_verdict"]["items"].pop()
        invalid.append(omitted)
        duplicate = self.envelope()
        duplicate["critic_verdict"]["items"][1] = dict(duplicate["critic_verdict"]["items"][0])
        invalid.append(duplicate)
        unverified = self.envelope()
        unverified["critic_verdict"]["items"][0]["verified"] = False
        invalid.append(unverified)
        for envelope in invalid:
            with self.subTest(envelope=envelope):
                assert self.record(envelope)["recorded"] is False
        assert not CriticVerdict.objects.filter(ticket=self.ticket).exists()
        assert self.counts() == before

    def test_absent_foreign_or_ambiguous_pr_binding_never_records(self) -> None:
        other = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        self.pr.ticket = other
        self.pr.save(update_fields=["ticket"])
        assert self.record()["recorded"] is False
        self.pr.ticket = self.ticket
        self.pr.save(update_fields=["ticket"])
        PullRequest.objects.create(
            ticket=self.ticket,
            overlay="t3-teatree",
            repo="example/project",
            iid="19",
            url="https://github.com/example/project/pull/19",
        )
        before = self.counts()
        assert self.record()["recorded"] is False
        assert not CriticVerdict.objects.filter(ticket=self.ticket).exists()
        assert self.counts() == before

    def test_uncited_pass_keeps_the_worker_instrumentation_gap(self) -> None:
        envelope = self.envelope()
        envelope["critic_verdict"]["items"][0]["citation"] = ""
        envelope["critic_verdict"]["items"][1]["status"] = "unknown"
        before = self.counts()
        assert self.record(envelope)["recorded"] is True
        verdict = CriticVerdict.objects.latest_for(ticket=self.ticket, transition="merge", head_sha=self.head)
        assert verdict is not None
        failed = verdict.failed_items()
        assert {item.slug for item in failed} == {"test_value", "cleanliness"}
        assert all(item.status == "instrumentation_gap" for item in failed)
        assert self.counts() == before

    def test_closed_target_and_conflicting_ledger_owner_are_refused(self) -> None:
        before = self.counts()
        self.query.backend.get_pr_open_state.return_value = PrOpenState.CLOSED
        assert self.record()["recorded"] is False
        self.query.backend.get_pr_open_state.return_value = PrOpenState.OPEN
        other = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        PullRequest.objects.create(
            ticket=other, repo="example/project", iid="18", url="https://github.com/Example/Project/pull/18"
        )
        assert self.record()["recorded"] is False
        assert not CriticVerdict.objects.filter(ticket=self.ticket).exists()
        assert self.counts() == before

    def test_a_verdict_arriving_during_live_read_is_not_overwritten(self) -> None:
        recorded = []

        def another_recorder() -> LiveHeadRead:
            recorded.append(
                CriticVerdict.record_from_envelope(
                    ticket=self.ticket,
                    transition="merge",
                    head_sha=self.head,
                    envelope=self.envelope()["critic_verdict"],
                )
            )
            return LiveHeadRead(sha=self.head, unreadable=False)

        self.query.live_head_read.side_effect = another_recorder
        before = self.counts()
        receipt = self.record()
        assert receipt["recorded"] is False
        assert receipt["existing"] is True
        assert receipt["verdict_id"] == recorded[0].pk
        assert CriticVerdict.objects.filter(ticket=self.ticket, head_sha=self.head).count() == 1
        assert self.counts() == before

    def test_previous_findings_need_current_cited_resolutions(self) -> None:
        old = self.envelope()["critic_verdict"]
        old["items"][0].update(status="fail", citation="tests/test_example.py:8")
        CriticVerdict.record_from_envelope(ticket=self.ticket, transition="merge", head_sha="b" * 40, envelope=old)
        before = self.counts()
        assert self.record()["recorded"] is False
        assert not CriticVerdict.objects.filter(ticket=self.ticket, head_sha=self.head).exists()
        fixed = self.envelope()
        fixed["critic_verdict"]["items"][0]["resolutions"] = [
            {"finding_id": f"{'b' * 40}:test_value:0", "status": "fixed", "citation": "tests/test_example.py:9"}
        ]
        assert self.record(fixed)["recorded"] is True
        assert self.counts() == before

    def test_unreadable_redundant_and_duplicate_review_evidence_cannot_be_ignored(self) -> None:
        redundant = ReviewEvidence(
            self.head, (), KillMatrix(self.head, (KillRow("tests/test_x.py::test_a", ("m1",), (), (), ("test_b",)),))
        )
        duplicate = ReviewEvidence(
            self.head, (DuplicateDefinition("src/example.py", "helper", 3, 9),), KillMatrix(self.head, ())
        )
        before = self.counts()
        for evidence in [redundant, duplicate, ReviewEvidenceError("bad receipt")]:
            with (
                self.subTest(evidence=evidence),
                patch("teatree.core.gates.critic_gate.dispatch_worktree_path", return_value="/tmp/review"),
                patch(
                    "teatree.quality.review_evidence.read_review_evidence",
                    side_effect=evidence if isinstance(evidence, Exception) else None,
                    return_value=evidence if isinstance(evidence, ReviewEvidence) else None,
                ),
            ):
                receipt = self.record()
                assert receipt["recorded"] is False
                assert not CriticVerdict.objects.filter(ticket=self.ticket, head_sha=self.head).exists()
        assert self.counts() == before

    def test_failed_nit_publication_keeps_the_verdict_and_the_native_recovery_marker(self) -> None:
        envelope = self.envelope()
        envelope["critic_verdict"]["items"][1]["points"] = [
            {"kind": "nit", "summary": "Rename helper", "file": "src/example.py", "line": 8}
        ]
        before = self.counts()
        with (
            patch.object(privacy_gate, "overlay_privacy_rules", return_value=([], [])),
            patch.object(privacy_gate, "_registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch("teatree.core.review.nit_publish.track_nits", side_effect=NitLaneError("forge readback failed")),
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            receipt = self.record(envelope)
        assert receipt["recorded"] is True
        assert "error" not in receipt
        assert CriticVerdict.objects.filter(ticket=self.ticket, head_sha=self.head).count() == 1
        self.ticket.refresh_from_db()
        assert self.ticket.extra["nit_publication"][self.head]["status"] == "failed"
        assert self.ticket.state == Ticket.State.TESTED
        assert self.counts() == before

    def test_extra_malformed_item_cannot_be_hidden_by_the_hand_recorder(self) -> None:
        envelope = self.envelope()
        envelope["critic_verdict"]["items"].append("not an item")
        before = self.counts()
        assert self.record(envelope)["recorded"] is False
        assert not CriticVerdict.objects.filter(ticket=self.ticket).exists()
        assert self.counts() == before

    def test_extra_malformed_item_does_not_spend_a_real_worker_dispatch(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=self.head, contract="c")
        assert dispatch is not None
        assert dispatch.task is not None
        before = self.counts()
        envelope = self.envelope()
        envelope["critic_verdict"]["items"].append("not an item")
        error = record_returned_critic_verdict(dispatch.task, envelope)
        assert "each item exactly once" in error
        assert not CriticVerdict.objects.filter(ticket=ticket).exists()
        dispatch.refresh_from_db()
        assert dispatch.state == CriticDispatch.State.DISPATCHED
        assert self.counts() == before

    def test_dispatched_hand_interleaving_refuses_without_breaking_worker_idempotency(self) -> None:
        dispatch = CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=self.head, contract="c")
        assert dispatch is not None
        assert dispatch.task is not None
        before = self.counts()
        incoming = self.envelope()
        incoming["critic_verdict"]["grader_identity"] = "codex-cold-current"
        competing = self.envelope()
        competing["critic_verdict"]["grader_identity"] = "codex-cold-competing"
        original_record = CriticRecorder.record
        inserted = []

        def interleave(recorder: CriticRecorder, result: dict, *, require_new: bool = False) -> str:
            assert not CriticVerdict.objects.filter(ticket=self.ticket, head_sha=self.head).exists()
            inserted.append(
                CriticVerdict.record_from_envelope(
                    ticket=self.ticket, transition="merge", head_sha=self.head, envelope=competing["critic_verdict"]
                )
            )
            return original_record(recorder, result, require_new=require_new)

        with patch.object(CriticRecorder, "record", interleave):
            receipt = self.record(incoming)

        assert len(inserted) == 1
        assert CriticVerdict.objects.filter(ticket=self.ticket, head_sha=self.head).count() == 1
        persisted = CriticVerdict.objects.get(ticket=self.ticket, head_sha=self.head)
        assert persisted.grader_identity == "codex-cold-competing"
        assert record_returned_critic_verdict(dispatch.task, incoming) == ""
        assert CriticVerdict.objects.filter(ticket=self.ticket, head_sha=self.head).count() == 1
        assert self.counts() == before
        assert receipt["recorded"] is False, {
            "receipt": receipt,
            "persisted_grader": persisted.grader_identity,
            "supplied_grader": incoming["critic_verdict"]["grader_identity"],
        }
        assert receipt["existing"] is True
        assert receipt["verdict_id"] == inserted[0].pk
