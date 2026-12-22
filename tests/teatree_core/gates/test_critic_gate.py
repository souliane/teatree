"""critic_gate: deterministic blocking teeth + async LLM advisory net.

Proves the rebuilt contract. Deterministic items (done_not_done / spec_not_plan /
completeness) REUSE the sibling gates, fire on absence, and are the ONLY items that
block. LLM items are judged by a recorded CriticVerdict (real judgment), never a
self-declared key — a verdict flagging one is mirrored to a CriticFinding but NEVER
blocks. On mark_delivered the async LLM critic is ENQUEUED when no fresh verdict covers
the head. Blocking a deterministic finding keeps the ticket RETRO_RECORDED. Its findings
SURVIVE the delivery atomic's rollback (execute_retrospect's after-the-block re-record).
No fixture injects an ``extra['critic']`` key — every producer is real
(PlanArtifact, MergeAudit, the ticket's graded Rubric, a recorded CriticVerdict).
"""

import datetime as dt
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core import tasks as core_tasks
from teatree.core.gates.critic_gate import (
    check_critic,
    record_critic_findings,
    record_returned_critic_verdict,
    run_critic,
)
from teatree.core.modelkit import gate_registry
from teatree.core.modelkit.task_failure_taxonomy import COMMENT_CHECK_PREFIX, is_comment_check_refusal
from teatree.core.models import (
    CriticDispatch,
    CriticFinding,
    CriticGateError,
    CriticVerdict,
    MergeAudit,
    MergeClear,
    PlanArtifact,
    PullRequest,
    Rubric,
    Session,
    Task,
    Ticket,
)
from teatree.core.models.plan_adequacy import all_negated_adequacy
from teatree.core.review import critic_rubric
from teatree.core.review.critic_rubric import CRITIC_RUBRIC, CriticRubricItem, RubricKind
from teatree.core.review.nit_lane import NitLaneError, NitPoint, NitReceipt
from teatree.core.review.nit_publish import has_nit_receipts
from teatree.core.runners.base import RunnerResult
from teatree.quality.duplicate_definitions import DuplicateDefinition
from teatree.quality.kill_matrix import KillMatrix, KillRow
from teatree.quality.review_evidence import ReviewEvidence, ReviewEvidenceError
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._owner_aliases import register_owner_aliases
from tests.factories import MergeAuditFactory, MergeClearFactory, MergeVoidFactory

_FORTY_HEX = "a" * 40
VOID_SLUG = "example-org/example-repo"
_LLM_SLUGS = ("coherence", "duplication", "deferred", "ignored_input", "unenforced_guarantee")


def _critic_envelope() -> dict:
    return {
        "summary": "critic done",
        "critic_verdict": {
            "grader_identity": "critic-agent-7",
            "items": [{"slug": "coherence", "status": "fail", "citation": "x conflated with y"}],
        },
    }


def _merge_critic_envelope() -> dict:
    return {
        "summary": "merge critic done",
        "critic_verdict": {
            "grader_identity": "critic-agent-7",
            "items": [
                {"slug": "test_value", "status": "pass", "citation": "tests/x.py:1 asserts the fix"},
                {"slug": "cleanliness", "status": "pass", "citation": "src/x.py:1 typed, no bloat"},
            ],
        },
    }


def _merge_audit(ticket: Ticket) -> None:
    clear = MergeClear.objects.create(
        ticket=ticket,
        pr_id=42,
        slug="souliane/teatree",
        reviewed_sha=_FORTY_HEX,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
    )
    MergeAudit.objects.create(clear=clear, merged_sha=_FORTY_HEX, required_checks_status="green")


def _clean_delivered_ticket() -> Ticket:
    """A RETRO_RECORDED ticket clean on all 3 deterministic items: adequate plan + merge audit + no open ACs.

    The all-negated manifest declares no acceptance criteria, which is the plan-recorded
    waiver ``completeness`` honours — so the twin is clean without a graded rubric.
    """
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.RETRO_RECORDED)
    PlanArtifact.objects.create(
        ticket=ticket,
        plan_text="plan body",
        recorded_by="planner",
        base_sha=_FORTY_HEX,
        adequacy=dict(all_negated_adequacy("clean delivery")),
    )
    _merge_audit(ticket)
    return ticket


def _strip_merge_evidence(ticket: Ticket) -> None:
    MergeAudit.objects.filter(clear__ticket=ticket).delete()
    MergeClear.objects.filter(ticket=ticket).delete()


def _record_critic(ticket: Ticket) -> None:
    """Run the critic and persist its findings (the advisory recording path)."""
    record_critic_findings(ticket, run_critic(ticket))


def _record_verdict(ticket: Ticket, *, slug: str, status: str, citation: str = "cite x.py:1") -> None:
    CriticVerdict.record_from_envelope(
        ticket=ticket,
        transition="mark_delivered",
        head_sha=_FORTY_HEX,
        envelope={
            "grader_identity": "critic-agent-7",
            "items": [{"slug": slug, "status": status, "citation": citation}],
        },
    )


class TestDeterministicItemsCaught(TestCase):
    """Each deterministic item, exhibited alone, produces a finding via the critic; the twin does not."""

    def test_spec_not_plan(self) -> None:
        ticket = _clean_delivered_ticket()
        PlanArtifact.objects.filter(ticket=ticket).delete()
        _record_critic(ticket)
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="spec_not_plan").exists()

    def test_done_not_done(self) -> None:
        ticket = _clean_delivered_ticket()
        _strip_merge_evidence(ticket)
        _record_critic(ticket)
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="done_not_done").exists()

    def test_completeness(self) -> None:
        ticket = _clean_delivered_ticket()
        PlanArtifact.objects.filter(ticket=ticket).update(
            adequacy={
                **dict(all_negated_adequacy("clean delivery")),
                "acceptance_criteria": {"content": ["AC-2 is delivered"]},
            }
        )
        Rubric.populate(ticket, ["AC-2 is delivered"])
        _record_critic(ticket)
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="completeness").exists()

    def test_clean_twin_records_nothing(self) -> None:
        ticket = _clean_delivered_ticket()
        _record_critic(ticket)
        assert CriticFinding.objects.filter(ticket=ticket).count() == 0


class TestLlmItemsCaught(TestCase):
    """Anti-vacuity for the semantic half: a recorded verdict flagging an LLM item is caught; the twin is not."""

    def test_each_flagged_llm_item_is_mirrored_and_the_clean_twin_is_not(self) -> None:
        for slug in _LLM_SLUGS:
            with self.subTest(slug=slug):
                caught = _clean_delivered_ticket()
                _record_verdict(caught, slug=slug, status="fail")
                _record_critic(caught)
                assert CriticFinding.objects.filter(ticket=caught, rubric_item=slug).exists(), f"{slug} not caught"

                twin = _clean_delivered_ticket()
                _record_verdict(twin, slug=slug, status="pass", citation="inspected, clean")
                _record_critic(twin)
                assert not CriticFinding.objects.filter(ticket=twin, rubric_item=slug).exists(), (
                    f"{slug} false positive"
                )


class TestEnqueue(TestCase):
    def test_mark_delivered_enqueues_the_async_critic_when_live_and_no_verdict(self) -> None:
        ticket = _clean_delivered_ticket()
        check_critic(ticket)
        dispatch = CriticDispatch.objects.filter(ticket=ticket, transition="mark_delivered").first()
        assert dispatch is not None
        assert dispatch.task is not None
        assert dispatch.task.phase == "critic_reviewing"  # its OWN phase, not "reviewing"

    def test_no_re_enqueue_when_a_verdict_already_covers_the_head(self) -> None:
        ticket = _clean_delivered_ticket()
        _record_verdict(ticket, slug="coherence", status="pass", citation="clean")
        check_critic(ticket)
        assert not CriticDispatch.objects.filter(ticket=ticket).exists()


class TestAlwaysOnCriticGate(TestCase):
    """The deterministic findings always block delivery."""

    def test_enforcing_blocks_on_a_deterministic_finding(self) -> None:
        ticket = _clean_delivered_ticket()
        _strip_merge_evidence(ticket)
        with pytest.raises(CriticGateError) as exc:
            check_critic(ticket)
        assert "done_not_done" in str(exc.value)
        assert "resolve the findings and re-run delivery" in str(exc.value)

    def test_enforcing_never_blocks_on_an_llm_finding(self) -> None:
        # A flagged LLM item is advisory — it records a finding but must NOT block delivery.
        ticket = _clean_delivered_ticket()
        _record_verdict(ticket, slug="coherence", status="fail")
        check_critic(ticket)  # no raise — LLM items never block
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="coherence").exists()

    def test_enforcing_passes_a_clean_delivery(self) -> None:
        ticket = _clean_delivered_ticket()
        check_critic(ticket)  # no raise


class TestReturnedVerdictRecording(TestCase):
    def test_records_the_verdict_and_mirrors_findings(self) -> None:
        ticket = _clean_delivered_ticket()
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        envelope = {
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [{"slug": "coherence", "status": "fail", "citation": "x conflated with y"}],
            }
        }
        error = record_returned_critic_verdict(dispatch.task, envelope)
        assert error == ""
        assert CriticVerdict.objects.filter(ticket=ticket).exists()
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="coherence").exists()

    def test_retry_at_the_same_head_keeps_exactly_one_verdict(self) -> None:
        ticket = _clean_delivered_ticket()
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        envelope = _critic_envelope()
        assert record_returned_critic_verdict(dispatch.task, envelope) == ""
        assert record_returned_critic_verdict(dispatch.task, envelope) == ""
        assert (
            CriticVerdict.objects.filter(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX).count() == 1
        )

    def test_refuses_a_maker_graded_verdict(self) -> None:
        ticket = _clean_delivered_ticket()
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        envelope = {"critic_verdict": {"grader_identity": "merge-loop", "items": []}}
        error = record_returned_critic_verdict(dispatch.task, envelope)
        assert "refused" in error
        assert not CriticVerdict.objects.filter(ticket=ticket).exists()

    def test_a_delivery_verdict_still_re_runs_the_delivery_rubric(self) -> None:
        ticket = _clean_delivered_ticket()
        _strip_merge_evidence(ticket)
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        assert record_returned_critic_verdict(dispatch.task, _critic_envelope()) == ""
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="done_not_done").exists()

    def test_non_critic_task_is_a_noop(self) -> None:
        ticket = _clean_delivered_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="x")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        assert record_returned_critic_verdict(task, {"critic_verdict": {"grader_identity": "critic-1"}}) == ""


class TestInstrumentationGap(TestCase):
    def test_a_raising_deterministic_predicate_is_recorded_as_instrumentation_gap(self) -> None:
        ticket = _clean_delivered_ticket()
        with patch("teatree.core.review.critic_rubric.spec_not_plan", side_effect=RuntimeError("boom")):
            _record_critic(ticket)
        finding = CriticFinding.objects.get(ticket=ticket, rubric_item="spec_not_plan")
        assert finding.status == CriticFinding.Status.INSTRUMENTATION_GAP


class TestStaleCleanup(TestCase):
    def test_a_now_clean_item_has_its_stale_finding_deleted(self) -> None:
        ticket = _clean_delivered_ticket()
        _strip_merge_evidence(ticket)
        _record_critic(ticket)
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="done_not_done").exists()
        _merge_audit(ticket)  # supply the merge evidence
        _record_critic(ticket)
        assert not CriticFinding.objects.filter(ticket=ticket, rubric_item="done_not_done").exists()


class TestCriticFsmGate(TestCase):
    def test_enforcing_delivery_is_refused_and_stays_retrospected(self) -> None:
        ticket = _clean_delivered_ticket()
        _strip_merge_evidence(ticket)
        with pytest.raises(CriticGateError):
            ticket.mark_delivered()
        assert ticket.state == Ticket.State.RETRO_RECORDED


class TestEnforcingBlockFindingsSurviveRollback(TestCase):
    """Findings survive the delivery atomic the block rolls back.

    Drives the REAL ``execute_retrospect`` task (which wraps mark_delivered in
    ``transaction.atomic()`` exactly as production does). Under enforcement a flawed
    delivery blocks, the atomic rolls back — and the CriticFinding rows must still exist
    because ``_persist_critic_block`` re-records them on a fresh sibling transaction.
    """

    def test_findings_persist_after_the_enforcing_block(self) -> None:
        ticket = _clean_delivered_ticket()
        _strip_merge_evidence(ticket)
        with patch("teatree.core.runners.RetroPhaseMarker") as retro:
            retro.return_value.run.return_value = RunnerResult(ok=True, detail="retro ok")
            result = core_tasks.execute_retrospect.func(ticket.pk)
        ticket.refresh_from_db()
        assert result["ok"] is False
        assert ticket.state == Ticket.State.RETRO_RECORDED  # the delivery was refused
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="done_not_done").exists()  # survived rollback
        dispatch = CriticDispatch.objects.get(ticket=ticket, transition="mark_delivered", head_sha="")
        assert dispatch.task is not None

    def test_retro_phase_marker_survives_the_enforcing_block(self) -> None:
        """The REAL marker: hoisting it out of the advance atomic is what keeps it durable.

        Moving ``RetroPhaseMarker(ticket).run()`` inside that atomic turns its
        ``merge_extra`` into a savepoint the ``CriticGateError`` unwinds, and the
        evidence that the retro phase was reached disappears with the refusal.
        """
        ticket = _clean_delivered_ticket()
        _strip_merge_evidence(ticket)
        result = core_tasks.execute_retrospect.func(ticket.pk)
        ticket.refresh_from_db()
        assert result["ok"] is False
        assert ticket.state == Ticket.State.RETRO_RECORDED
        assert ticket.extra.get("retro_scheduled") is True


class TestTheDecisionModelReadsEachCriticFindingBesideItsItem(TestCase):
    def test_a_delivery_item_naming_a_problem_is_read_as_its_finding_and_coherence_is_not(self) -> None:
        register_owner_aliases("acme")
        ticket = _clean_delivered_ticket()
        Ticket.objects.filter(pk=ticket.pk).update(issue_url="https://gitlab.com/acme/app/-/issues/5")
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        items = [
            {"slug": "coherence", "status": "fail", "citation": "x conflated with y"},
            {"slug": "duplication", "status": "fail", "citation": "src/a.py:3 copies parse_date from src/dates.py"},
            {"slug": "deferred", "status": "pass", "citation": "every deferral names a filed ticket"},
        ]
        envelope = {"summary": "critic done", "critic_verdict": {"grader_identity": "critic-agent-7", "items": items}}

        with (
            DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model,
            self.captureOnCommitCallbacks(execute=False),
        ):
            record_result_envelope(dispatch.task, envelope)

        lead = "A critic's finding about a change, with the excerpt it cites:"
        assert [body["state"] for body in model.bodies if body["state"].startswith(lead)] == [
            f"{lead}\nsrc/a.py:3 copies parse_date from src/dates.py",
            f"{lead}\nevery deferral names a filed ticket",
        ]
        assert [
            (row["kind"], row["llm_choice"], row["used"]) for row in recorded_rows() if row["kind"] == "critic_item"
        ] == [
            ("critic_item", 1, "llm"),
            ("critic_item", 5, "llm"),
        ]


class TestProductionRecordingPath(TestCase):
    """The LLM half must LAND through the REAL record_result_envelope, not only a direct call.

    The subtle production bug: a completed critic task flows through
    ``record_result_envelope``, which runs ``check_evidence`` BEFORE
    ``record_returned_critic_verdict``. Under the old ``phase="reviewing"`` wiring a
    critic result (only ``critic_verdict``) FAILED the reviewing evidence gate →
    ``_record_failure`` → the verdict was never recorded. The dedicated
    ``critic_reviewing`` phase (with its own ``critic_verdict`` evidence contract) closes it.
    """

    def test_verdict_and_finding_land_through_record_result_envelope(self) -> None:
        ticket = _clean_delivered_ticket()
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        assert dispatch.task.phase == "critic_reviewing"
        with self.captureOnCommitCallbacks(execute=False):
            record_result_envelope(dispatch.task, _critic_envelope())
        assert CriticVerdict.objects.filter(ticket=ticket).exists()
        assert CriticFinding.objects.filter(ticket=ticket, rubric_item="coherence").exists()

    def test_unreadable_diff_rearms_without_recording_failed_items(self) -> None:
        ticket = _clean_delivered_ticket()
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="grade")
        assert dispatch is not None
        first_task = dispatch.task
        assert first_task is not None
        result = {
            "summary": "The critic could not produce a grade",
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [
                    {"slug": "test_value", "status": "unverified", "citation": "diff read unavailable"},
                    {"slug": "cleanliness", "status": "unverified", "citation": "diff read unavailable"},
                ],
            },
        }

        with self.captureOnCommitCallbacks(execute=False):
            attempt = record_result_envelope(first_task, result)

        dispatch.refresh_from_db()
        first_task.refresh_from_db()
        assert attempt.error
        assert first_task.status == Task.Status.FAILED
        assert dispatch.state == CriticDispatch.State.DISPATCHED
        assert not CriticVerdict.objects.filter(ticket=ticket, transition="merge").exists()
        assert not CriticFinding.objects.filter(ticket=ticket, transition="merge").exists()
        assert dispatch.attempts == 2
        assert dispatch.task_id != first_task.pk
        assert CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="grade") is None

    def test_missing_merge_item_rearms_without_covering_the_head(self) -> None:
        ticket = _clean_delivered_ticket()
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="grade")
        assert dispatch is not None
        assert dispatch.task is not None
        result = {
            "summary": "Only test value was graded",
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [{"slug": "test_value", "status": "pass", "citation": "tests/x.py:1"}],
            },
        }

        with self.captureOnCommitCallbacks(execute=False):
            attempt = record_result_envelope(dispatch.task, result)

        dispatch.refresh_from_db()
        assert attempt.error
        assert dispatch.state == CriticDispatch.State.DISPATCHED
        assert dispatch.attempts == 2
        assert not CriticVerdict.objects.filter(ticket=ticket, transition="merge", head_sha=_FORTY_HEX).exists()

    def test_critic_who_calls_unreadable_diff_a_failure_still_retries(self) -> None:
        ticket = _clean_delivered_ticket()
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="grade")
        assert dispatch is not None
        first_task = dispatch.task
        assert first_task is not None
        result = {
            "summary": "Could not grade the change: I could not read the diff with the available tools",
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [
                    {"slug": "test_value", "status": "fail", "citation": "unverified: diff unavailable"},
                    {"slug": "cleanliness", "status": "fail", "citation": "unverified: diff unavailable"},
                ],
            },
        }

        with self.captureOnCommitCallbacks(execute=False):
            attempt = record_result_envelope(first_task, result)

        dispatch.refresh_from_db()
        assert attempt.error
        assert dispatch.attempts == 2
        assert not CriticVerdict.objects.filter(ticket=ticket, transition="merge").exists()
        assert not CriticFinding.objects.filter(ticket=ticket, transition="merge").exists()

    def test_red_before_the_reviewing_phase_wiring_records_nothing(self) -> None:
        # Prove the dedicated phase is load-bearing: on the OLD wiring (phase="reviewing")
        # the same critic result fails check_evidence("reviewing") -> _record_failure -> the
        # verdict is NEVER recorded. This is the exact production dead-path the fix closes.
        ticket = _clean_delivered_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="critic-dispatch")
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="reviewing",
            execution_reason="c",
        )
        CriticDispatch.objects.create(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, task=task)
        with self.captureOnCommitCallbacks(execute=False):
            record_result_envelope(task, _critic_envelope())
        assert not CriticVerdict.objects.filter(ticket=ticket).exists()
        assert not CriticFinding.objects.filter(ticket=ticket, rubric_item="coherence").exists()


class TestMergeVerdictBeforeTheMerge(TestCase):
    """A merge critic's verdict returning before the merge must not judge the delivery rubric."""

    def _merge_verdict_returned_before_the_merge(self) -> Ticket:
        ticket = _clean_delivered_ticket()
        _strip_merge_evidence(ticket)
        ticket.state = Ticket.State.REVIEW_REQUESTED
        ticket.save(update_fields=["state"])
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        with self.captureOnCommitCallbacks(execute=False):
            record_result_envelope(dispatch.task, _merge_critic_envelope())
        return ticket

    def test_records_the_merge_verdict_and_no_delivery_finding(self) -> None:
        ticket = self._merge_verdict_returned_before_the_merge()
        assert CriticVerdict.objects.filter(ticket=ticket, transition="merge").exists()
        assert not CriticFinding.objects.filter(ticket=ticket, transition="mark_delivered").exists()

    def test_the_ticket_delivers_once_the_merge_lands(self) -> None:
        ticket = self._merge_verdict_returned_before_the_merge()
        _merge_audit(ticket)
        ticket.state = Ticket.State.RETRO_RECORDED
        ticket.save(update_fields=["state"])
        result = core_tasks.execute_retrospect.func(ticket.pk)
        ticket.refresh_from_db()
        assert result["ok"] is True
        assert ticket.state == Ticket.State.DELIVERED
        assert not CriticFinding.objects.filter(ticket=ticket, rubric_item="done_not_done").exists()


class TestMergeNitPublication(TestCase):
    def test_a_nit_no_merge_request_can_carry_is_recorded_as_a_note_and_the_verdict_stands(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        for iid in ("4040", "4041"):
            PullRequest.objects.create(
                ticket=ticket,
                overlay="t3-teatree",
                url=f"https://github.com/souliane/teatree/pull/{iid}",
                repo="souliane/teatree",
                iid=iid,
            )
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        result = _merge_critic_envelope()
        result["critic_verdict"]["items"][1]["points"] = [
            {"kind": "nit", "summary": "Rename helper", "file": "src/example.py", "line": 8}
        ]
        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
        ):
            error = record_returned_critic_verdict(dispatch.task, result)

        assert error == ""
        recorded = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=_FORTY_HEX)
        assert recorded is not None
        assert [point.kind for item in recorded.item_verdicts() for point in item.points] == ["note"]
        ticket.refresh_from_db()
        assert "nit_publication" not in ticket.extra

    def test_a_nit_is_published_on_the_one_open_merge_request_beside_a_merged_one(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        merged_url, open_url = (f"https://github.com/souliane/teatree/pull/{iid}" for iid in ("650", "986"))
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url=merged_url,
            repo="souliane/teatree",
            iid="650",
            state=PullRequest.State.MERGED,
        )
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=open_url, repo="souliane/teatree", iid="986"
        )
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        point = NitPoint("src/example.py", 8, "Rename helper")
        result = _merge_critic_envelope()
        result["critic_verdict"]["items"][1]["points"] = [
            {"kind": "nit", "summary": point.summary, "file": point.file, "line": point.line}
        ]
        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch(
                "teatree.core.review.nit_publish.track_nits",
                return_value=NitReceipt(("thread-1",), _FORTY_HEX),
            ),
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            assert record_returned_critic_verdict(dispatch.task, result) == ""
        ticket.refresh_from_db()
        assert has_nit_receipts(ticket, open_url, _FORTY_HEX, (point,))

    def test_redundant_test_row_cannot_be_ignored_by_critic(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        evidence = ReviewEvidence(
            _FORTY_HEX, (), KillMatrix(_FORTY_HEX, (KillRow("tests/test_x.py::test_a", ("m1",), (), (), ("test_b",)),))
        )
        with (
            patch("teatree.core.gates.critic_gate.dispatch_worktree_path", return_value="/tmp/review"),
            patch("teatree.quality.review_evidence.read_review_evidence", return_value=evidence),
        ):
            error = record_returned_critic_verdict(dispatch.task, _merge_critic_envelope())
        assert "redundant_with row" in error
        assert error.count("critic evidence unavailable:") == 1
        assert CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=_FORTY_HEX) is None

    def test_duplicate_definition_needs_a_cited_blocking_cleanliness_point(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        evidence = ReviewEvidence(
            _FORTY_HEX,
            (DuplicateDefinition("src/example.py", "helper", 3, 9),),
            KillMatrix(_FORTY_HEX, ()),
        )
        with (
            patch("teatree.core.gates.critic_gate.dispatch_worktree_path", return_value="/tmp/review"),
            patch("teatree.quality.review_evidence.read_review_evidence", return_value=evidence),
        ):
            error = record_returned_critic_verdict(dispatch.task, _merge_critic_envelope())
        assert "duplicate definition src/example.py:9 needs a blocking cleanliness point" in error
        assert error.count("critic evidence unavailable:") == 1
        assert CriticVerdict.objects.filter(ticket=ticket, transition="merge", head_sha=_FORTY_HEX).count() == 0
        dispatch.refresh_from_db()
        assert dispatch.state == CriticDispatch.State.DISPATCHED

    def test_unreadable_review_evidence_becomes_a_critic_refusal(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        with (
            patch("teatree.core.gates.critic_gate.dispatch_worktree_path", return_value="/tmp/review"),
            patch(
                "teatree.quality.review_evidence.read_review_evidence", side_effect=ReviewEvidenceError("bad receipt")
            ),
        ):
            error = record_returned_critic_verdict(dispatch.task, _merge_critic_envelope())
        assert error == "critic evidence unavailable: bad receipt"
        assert CriticVerdict.objects.filter(ticket=ticket, transition="merge", head_sha=_FORTY_HEX).count() == 0

    def test_unpostable_critic_nit_is_recorded_as_a_note_and_never_refuses(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        result = _merge_critic_envelope()
        result["critic_verdict"]["items"][1]["points"] = [
            {"kind": "nit", "summary": "this is missing a blank line", "file": "x.py", "line": 1}
        ]
        assert record_returned_critic_verdict(dispatch.task, result) == ""
        recorded = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=_FORTY_HEX)
        assert recorded is not None
        assert [point.kind for item in recorded.item_verdicts() for point in item.points] == ["note"]

    def test_public_critic_nit_home_path_is_recorded_as_a_note_and_never_refuses(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url="https://github.com/souliane/teatree/pull/4040",
            repo="souliane/teatree",
            iid="4040",
        )
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        result = _merge_critic_envelope()
        result["critic_verdict"]["items"][1]["points"] = [
            {
                "kind": "nit",
                "summary": "Inspect /home/example/private.txt",  # privacy-scan:allow (fake fixture path, not PII)
                "file": "x.py",
                "line": 1,
            }
        ]
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
        ):
            error = record_returned_critic_verdict(dispatch.task, result)

        assert error == ""
        recorded = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=_FORTY_HEX)
        assert recorded is not None
        assert [point.kind for item in recorded.item_verdicts() for point in item.points] == ["note"]

    def test_critic_verdict_stamps_inline_nit_receipt(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        pr_url = "https://github.com/souliane/teatree/pull/4040"
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=pr_url, repo="souliane/teatree", iid="4040")
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        point = NitPoint("src/example.py", 8, "Rename helper")
        result = {
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": "tests/test_example.py::test_behavior"},
                    {
                        "slug": "cleanliness",
                        "status": "fail",
                        "citation": "src/example.py:8",
                        "points": [{"kind": "nit", "summary": point.summary, "file": point.file, "line": point.line}],
                    },
                ],
            }
        }
        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch(
                "teatree.core.review.nit_publish.track_nits",
                return_value=NitReceipt(("thread-1",), _FORTY_HEX),
            ) as track,
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            assert record_returned_critic_verdict(dispatch.task, result) == ""
        track.assert_called_once()
        ticket.refresh_from_db()
        assert has_nit_receipts(ticket, pr_url, _FORTY_HEX, (point,))

    def test_a_failed_nit_publication_leaves_the_recorded_verdict_standing_and_the_receipt_gap_retryable(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        pr_url = "https://github.com/souliane/teatree/pull/4040"
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=pr_url, repo="souliane/teatree", iid="4040")
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        result = {
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": "tests/test_example.py::test_behavior"},
                    {
                        "slug": "cleanliness",
                        "status": "pass",
                        "citation": "src/example.py:8",
                        "points": [{"kind": "nit", "summary": "Rename helper", "file": "src/example.py", "line": 8}],
                    },
                ],
            }
        }
        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch("teatree.core.review.nit_publish.track_nits", side_effect=NitLaneError("forge readback failed")),
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            with self.assertLogs("teatree.core.gates.critic_gate", level="WARNING") as logged:
                assert record_returned_critic_verdict(dispatch.task, result) == ""
            assert "forge readback failed" in "".join(logged.output)
        dispatch.refresh_from_db()
        assert dispatch.state == CriticDispatch.State.RESOLVED
        assert CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=_FORTY_HEX) is not None
        ticket.refresh_from_db()
        assert ticket.extra["nit_publication"][_FORTY_HEX]["status"] == "failed"
        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch(
                "teatree.core.review.nit_publish.track_nits",
                return_value=NitReceipt(("thread-1",), _FORTY_HEX),
            ),
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            assert record_returned_critic_verdict(dispatch.task, result) == ""
        ticket.refresh_from_db()
        assert ticket.extra["nit_publication"][_FORTY_HEX]["status"] == "published"

    def test_a_comment_check_refusal_still_fails_the_critic_verdict_so_the_critic_can_revise_the_nit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        pr_url = "https://github.com/souliane/teatree/pull/4041"
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=pr_url, repo="souliane/teatree", iid="4041")
        dispatch = CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=_FORTY_HEX, contract="c")
        assert dispatch is not None
        refusal = f"{COMMENT_CHECK_PREFIX}project chatter; revise the NIT and retry this head"
        result = {
            "critic_verdict": {
                "grader_identity": "critic-agent-7",
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": "tests/test_example.py::test_behavior"},
                    {
                        "slug": "cleanliness",
                        "status": "pass",
                        "citation": "src/example.py:8",
                        "points": [{"kind": "nit", "summary": "Rename helper", "file": "src/example.py", "line": 8}],
                    },
                ],
            }
        }
        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch("teatree.core.review.nit_publish.track_nits", side_effect=NitLaneError(refusal)),
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            error = record_returned_critic_verdict(dispatch.task, result)

        assert error == f"critic verdict recording refused: {refusal}"
        assert is_comment_check_refusal(error)
        assert CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=_FORTY_HEX) is not None


class TestTransitionScoping(TestCase):
    """check_critic evaluates only the mark_delivered rubric subset.

    A deterministic item keyed to another transition, injected into the registry, must NOT
    be run by the mark_delivered gate — otherwise a plan/merge critic's items would fire at
    the wrong FSM point. Anti-vacuity: the same ticket makes the mark_delivered items fire,
    so the exclusion is a real filter, not an empty pass.
    """

    def test_run_critic_ignores_a_foreign_transition_item(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.RETRO_RECORDED)
        foreign = CriticRubricItem(
            slug="plan_transition_probe",
            adversarial_question="a plan-transition item must not run at mark_delivered",
            kind=RubricKind.DETERMINISTIC,
            origin="plan critic",
            predicate_path="teatree.core.review.critic_rubric.spec_not_plan",
            blocking=True,
            transition="plan",
        )
        with patch.object(critic_rubric, "CRITIC_RUBRIC", (*CRITIC_RUBRIC, foreign)):
            specs = run_critic(ticket)
        flagged = {spec.rubric_item for spec in specs}
        assert "plan_transition_probe" not in flagged
        assert "spec_not_plan" in flagged  # the mark_delivered items DID run — not a blanket-empty pass


class TestDeliveredHeadIgnoresAVoidedMerge(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.RETRO_RECORDED)
        valid = MergeClearFactory(ticket=self.ticket, slug=VOID_SLUG, pr_id=40)
        MergeAuditFactory(clear=valid, merged_sha="B" * 40, merged_at=timezone.now() - dt.timedelta(hours=1))
        voided = MergeClearFactory(ticket=self.ticket, slug=VOID_SLUG, pr_id=41)
        MergeAuditFactory(clear=voided, merged_sha="c" * 40, merged_at=timezone.now())
        MergeVoidFactory(slug=VOID_SLUG, pr_id=41)

    def test_the_newest_audit_of_a_voided_pr_gives_way_to_the_valid_one(self) -> None:
        assert {spec.head_sha for spec in run_critic(self.ticket)} == {"b" * 40}

    def test_no_delivered_head_once_every_merge_is_voided(self) -> None:
        MergeVoidFactory(slug=VOID_SLUG, pr_id=40)

        assert {spec.head_sha for spec in run_critic(self.ticket)} == {""}


class TestRegistration(TestCase):
    def test_critic_gate_is_registered(self) -> None:
        assert gate_registry.get_gate("critic") is check_critic
