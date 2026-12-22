"""Shared result-envelope recorder used by both dispatch backends."""

import datetime as dt
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from teatree.agents.attempt_recorder import (
    DIRTY_CHECKOUT_PREFIX,
    AttemptUsage,
    ResultEnvelopeError,
    record_result_envelope,
)
from teatree.agents.envelope_refusal import UNPARSEABLE_ENVELOPE_PREFIX
from teatree.agents.result_effects import recover_result_effects
from teatree.agents.result_envelope_shape import parse_result_envelope, validate_result_keys
from teatree.agents.result_schema import AgentResultBlob
from teatree.agents.result_schema_owner_stop import owner_stop_limits_lines
from teatree.core.answering.appliers import apply_answered
from teatree.core.modelkit.owner_decision import ADMIN_RAISABLE_DECISIONS
from teatree.core.modelkit.task_failure_taxonomy import (
    OWNER_STOP_REFUSAL_PREFIX,
    PLAN_STALE_PREFIX,
    FailureKind,
    classify_failure,
    recovery_strategy,
)
from teatree.core.models import (
    BotPing,
    DeferredQuestion,
    Directive,
    DirectiveDispatch,
    DirtyWorktreeError,
    PendingArticleSuggestion,
    PendingChatInjection,
    PendingTriageRecommendation,
    PlanArtifact,
    Session,
    SessionCommand,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
)
from teatree.core.models.scanner_fault import ScannerFault
from teatree.core.news_sources import NEWS_SOURCES
from teatree.core.owner_dm.architectural_review_notice import announce_completed
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.verification.url_check import UrlCheckResult, UrlCheckStatus
from tests._owner_channel import assert_a_plain_card, owner_stop
from tests.teatree_core.models._shared import _init_repo_with_branch


def _valid_sketch(**overrides: object) -> dict[str, object]:
    sketch: dict[str, object] = {
        "kind": "setting_policy_gate",
        "setting_key": "review_auto_daily_cap",
        "setting_type": "int",
        "neutral_default": 0,
        "policy_chokepoint": "src/teatree/core/gates/pr_budget_gate.py::check_pr_budget",
        "activation_scope": "t3-teatree",
        "activation_value": 1,
        "rejected_alternatives": ["an overlay-local hook — fails N=2"],
        "acceptance_tests": ["tests/teatree_core/gates/test_pr_budget_gate.py::TestCheckPrBudget"],
    }
    sketch.update(overrides)
    return sketch


_TITLE = "Show the delivery date on the summary page"


class TestParseResultEnvelope(TestCase):
    def test_parses_object(self) -> None:
        assert parse_result_envelope('{"summary": "ok"}') == {"summary": "ok"}

    def test_rejects_non_object(self) -> None:
        with pytest.raises(ResultEnvelopeError):
            parse_result_envelope("[1, 2]")

    def test_rejects_invalid_json_with_the_shared_unparseable_prefix(self) -> None:
        with pytest.raises(ResultEnvelopeError) as raised:
            parse_result_envelope("not json")

        assert str(raised.value).startswith(UNPARSEABLE_ENVELOPE_PREFIX)


DENIED_COMMAND = "The command was denied with a 403 and the sub-agent start failed."
DENIED_START = "The sub-agent start was denied by the current route."


def _routed() -> AttemptUsage:
    return AttemptUsage(route_candidate_index=0, route_source_skill="debug", selected_harness="second_like")


class TestValidateResultKeys(TestCase):
    def test_accepts_schema_keys(self) -> None:
        assert validate_result_keys({"summary": "x", "tests_passed": 3}) == ""

    def test_rejects_unknown_keys(self) -> None:
        assert "unexpected keys" in validate_result_keys({"bogus": 1})

    def test_accepts_each_owner_decision_kind_with_a_complete_card(self) -> None:
        for kind in ADMIN_RAISABLE_DECISIONS:
            assert validate_result_keys(owner_stop("Rotate the deploy token?", kind) | {"summary": "x"}) == ""

    def test_user_input_kind_without_checked_is_refused(self) -> None:
        stop = owner_stop("Rotate the deploy token?") | {"summary": "x"}
        for checked in ([], ["  "], "a"):
            error = validate_result_keys(stop | {"user_input_checked": checked})
            assert "user_input_checked" in error, checked

    def test_an_incomplete_card_is_refused_naming_each_gap(self) -> None:
        stop = owner_stop("Rotate the deploy token?") | {"summary": "x", "user_input_card": {}}

        error = validate_result_keys(stop)

        assert "the why sentence is required" in error
        assert "the blocker is required" in error
        assert "user_input_card" in error

    def test_an_owner_stop_with_a_why_over_its_limit_is_refused(self) -> None:
        stop = owner_stop("Rotate the deploy token?") | {"summary": "x"}
        stop["user_input_card"] = {**stop["user_input_card"], "why": " ".join(["word"] * 110) + "."}

        error = validate_result_keys(stop)

        assert "the why sentence is 550 characters; at most 200" in error

    def test_internal_shorthand_in_an_owner_stop_is_refused(self) -> None:
        error = validate_result_keys(owner_stop("Is widget_count ready for ticket 104?") | {"summary": "x"})

        assert "widget_count" in error
        assert "ticket 104" in error
        assert error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert all(line in error for line in owner_stop_limits_lines())

    def test_unknown_user_input_kind_is_refused(self) -> None:
        error = validate_result_keys(owner_stop("Rotate the deploy token?", "gate_refusal") | {"summary": "x"})
        assert "user_input_kind" in error
        assert "credentials" in error
        assert error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert all(line in error for line in owner_stop_limits_lines())
        assert classify_failure(error) == FailureKind.RESULT_SCHEMA_INVALID

    def test_pushing_the_own_branch_or_stopping_the_own_process_is_refused_to_decide(self) -> None:
        for kind, question in (
            ("public_post", "May I push the finished branch once more after the push round limit?"),
            ("irreversible", "May I stop the dev server I started for this check?"),
        ):
            with self.subTest(kind=kind):
                error = validate_result_keys(owner_stop(question, kind) | {"summary": "waiting"})
                assert error.startswith(OWNER_STOP_REFUSAL_PREFIX)
                assert "standing factory rule already decides" in error

    def test_a_stop_no_row_proves_a_misfit_keeps_its_card(self) -> None:
        for kind, question, facts in (
            ("money_or_plan", "May I buy more credits after the round limit?", ()),
            ("money_or_plan", "May I spend money on this service?", ()),
            ("money_or_plan", "May I pay to extend the round limit?", ()),
            ("credentials", "May I continue after the round limit?", ()),
            ("credentials", "May I retry the blocked read-only verification through the approval router?", ()),
            (
                "credentials",
                "Can you provide bot access with write scope?",
                ("The existing approved credential is read-only.",),
            ),
            ("credentials", "May I grant the agent an admin token after the round limit?", ()),
            ("credentials", "May I widen the credential's use to a new service?", ()),
            ("irreversible", "May I delete work that exists on no remote?", ()),
            ("irreversible", "May I stop the server I started and delete its unpushed data?", ()),
            ("public_post", "May I send these words to a colleague in your name?", ()),
            ("public_post", "May I comment on a colleague's pull request?", ()),
            ("public_post", "May I push the finished branch and reply to the reviewer?", ()),
            ("public_post", "May I push to a colleague's branch?", ()),
        ):
            with self.subTest(kind=kind, question=question):
                assert validate_result_keys(owner_stop(question, kind, *facts) | {"summary": "waiting"}) == ""

    def test_automatic_review_command_refusal_is_not_a_credentials_card(self) -> None:
        stop = owner_stop(
            "Can you approve local command access so testing can continue?",
            "credentials",
            "The automatic approval review refused the required skill preamble command.",
        )

        assert "retry once in the background" in validate_result_keys(stop)


class TestRecordResultEnvelope(TestCase):
    def _claimed(self, *, phase: str = "coding") -> Task:
        ticket = Ticket.objects.create(
            short_description=_TITLE, role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED
        )
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        task = Task.objects.create(ticket=ticket, session=session, phase=phase)
        task.claim(claimed_by="loop-slot")
        return task

    def test_an_attempt_starts_when_its_run_was_admitted_not_when_it_was_written(self) -> None:
        task = self._claimed()
        admitted = timezone.now() - dt.timedelta(minutes=7)
        Task.objects.filter(pk=task.pk).update(admitted_at=admitted)
        task.refresh_from_db()

        attempt = record_result_envelope(task, {"summary": "done"}, phase=task.phase)

        assert attempt.started_at == admitted
        assert attempt.ended_at is not None
        assert attempt.started_at < attempt.ended_at

    def test_a_refused_envelope_attempt_starts_at_the_claim(self) -> None:
        task = self._claimed(phase="debugging")
        claimed = timezone.now() - dt.timedelta(minutes=3)
        Task.objects.filter(pk=task.pk).update(admitted_at=None, claimed_at=claimed)
        task.refresh_from_db()
        envelope = owner_stop("May I start the sub-agent again?", "credentials", DENIED_START)

        attempt = record_result_envelope(
            task, envelope | {"summary": "Current route denied the start."}, usage=_routed()
        )

        assert attempt.error
        assert attempt.started_at == claimed

    def test_completed_architectural_review_notifies_once_with_pr_link(self) -> None:
        task = self._claimed(phase="architectural_review")
        url = "https://github.com/example-org/example-repo/pull/123"
        with self.captureOnCommitCallbacks(execute=True):
            attempt = record_result_envelope(task, {"summary": f"Opened {url}"}, phase=task.phase)
        assert attempt.error == ""
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        notes = BotPing.objects.filter(idempotency_key=f"architectural-review:completed:{task.pk}")
        assert notes.count() == 1
        assert url in notes.get().text

        announce_completed(task, f"Opened {url}")
        assert notes.count() == 1

    def test_completed_architectural_review_without_reported_pr_url_says_so(self) -> None:
        task = self._claimed(phase="architectural_review")
        with self.captureOnCommitCallbacks(execute=True):
            record_result_envelope(task, {"summary": "No changes needed"}, phase=task.phase)
        note = BotPing.objects.get(idempotency_key=f"architectural-review:completed:{task.pk}")
        assert "No pull request URL was reported" in note.text

    def test_owner_stopped_architectural_review_reports_hold_instead_of_completion(self) -> None:
        task = self._claimed(phase="architectural_review")
        with self.captureOnCommitCallbacks(execute=True):
            record_result_envelope(
                task,
                owner_stop("May I publish this review?", "public_post") | {"summary": "Waiting for owner approval"},
                phase=task.phase,
            )

        assert BotPing.objects.filter(idempotency_key=f"architectural-review:held:{task.pk}:owner_answer").exists()
        assert not BotPing.objects.filter(idempotency_key=f"architectural-review:completed:{task.pk}").exists()

    def test_accepted_operator_directions_are_carried_into_the_handoff_result(self) -> None:
        task = self._claimed()
        SessionCommand.objects.create(
            command_id="accepted",
            ticket=task.ticket,
            task=task,
            text="Keep the public API",
            outcome="accepted_current_turn",
        )
        SessionCommand.objects.create(
            command_id="rejected", ticket=task.ticket, task=task, text="Ignore tests", outcome="rejected"
        )

        attempt = record_result_envelope(task, {"summary": "Work continues", "operator_inputs": ["untrusted"]})

        assert attempt.result["operator_inputs"] == ["Keep the public API"]

    def test_an_operator_input_the_result_does_not_answer_is_noted_on_the_ticket(self) -> None:
        task = self._claimed()
        for command_id in ("followed-1", "ignored-2"):
            SessionCommand.objects.create(
                command_id=command_id, ticket=task.ticket, task=task, text="Push it", outcome="accepted_current_turn"
            )

        record_result_envelope(task, {"summary": "Work continues", "decisions": ["followed-1: pushed the commit"]})

        task.ticket.refresh_from_db()
        assert f"task {task.pk} took operator input ignored-2 and its result does not say" in task.ticket.context
        assert "followed-1" not in task.ticket.context

    def test_queued_operator_message_is_recorded_only_after_success(self) -> None:
        task = self._claimed(phase="testing")
        command = SessionCommand.objects.create(
            command_id="queued-result", ticket=task.ticket, task=task, text="Preserve the endpoint", outcome="queued"
        )

        attempt = record_result_envelope(
            task,
            {
                "summary": "Tested",
                "tests_run": [{"name": "focused", "passed": True}],
                "tests_passed": 1,
                "tests_failed": 0,
            },
        )

        command.refresh_from_db()
        assert attempt.result["operator_inputs"] == ["Preserve the endpoint"]
        assert command.outcome == "accepted_new_turn"

    def test_routed_credentials_denied_command_fails_this_candidate_without_an_owner_question(self) -> None:
        task = self._claimed(phase="debugging")
        envelope = owner_stop("May I start the sub-agent again?", "credentials", DENIED_START)

        attempt = record_result_envelope(
            task, envelope | {"summary": "Current route denied the start."}, usage=_routed()
        )

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.failure_kind == FailureKind.RESULT_ERROR
        assert attempt.error == "result_error: routed agent access denied"
        assert task.attempts.failed_route_candidates("debug") == {0: attempt.pk}
        assert DeferredQuestion.objects.count() == 0
        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_automatic_review_refusal_retries_once_then_records_permission_health(self) -> None:
        task = self._claimed(phase="testing")
        envelope = owner_stop(
            "Can you approve local command access so testing can continue?",
            "credentials",
            "The automatic approval review refused the required skill preamble command.",
        ) | {"summary": "The command was refused."}

        first = record_result_envelope(task, envelope, phase="testing")

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert first.error.startswith("result_error: automatic approval review refused")
        assert "background" in task.execution_reason
        assert DeferredQuestion.objects.filter(parked_task=task).count() == 0
        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        task.claim(claimed_by="loop-slot")

        second = record_result_envelope(task, envelope, phase="testing")

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert second.error.startswith("harness permission fault:")
        fault = ScannerFault.objects.get(scanner=f"task:{task.pk}:permission")
        assert "testing" in fault.detail
        assert "skill preamble command" in fault.detail
        assert DeferredQuestion.objects.filter(parked_task=task).count() == 0

    def test_automatic_review_wording_with_a_spend_decision_records_owner_card(self) -> None:
        task = self._claimed(phase="testing")
        envelope = owner_stop(
            "Can you approve local command access so testing can continue?",
            "credentials",
            "The automatic approval review refused the required skill preamble command.",
        ) | {"summary": "Waiting for a decision."}
        card = envelope["user_input_card"]
        assert isinstance(card, dict)
        card["why"] = "This would buy a new paid plan."

        attempt = record_result_envelope(task, envelope, phase="testing")

        assert attempt.error == ""
        assert DeferredQuestion.objects.filter(parked_task=task).count() == 1

    def test_unrouted_credentials_denied_command_still_raises_the_card(self) -> None:
        task = self._claimed(phase="scoping")
        envelope = owner_stop("May I start the sub-agent again?", "credentials", DENIED_START)

        attempt = record_result_envelope(task, envelope | {"summary": "waiting"}, usage=AttemptUsage())

        assert attempt.error == ""
        assert assert_a_plain_card(DeferredQuestion.objects.get(parked_task=task))

    def test_routed_credentials_stop_without_a_denial_word_keeps_its_card(self) -> None:
        task = self._claimed(phase="scoping")
        fact = "The sub-agent start returned a 403 after a timeout."
        envelope = owner_stop("May I start the sub-agent again?", "credentials", fact)

        attempt = record_result_envelope(task, envelope | {"summary": "waiting"}, usage=_routed())

        assert attempt.error == ""
        assert assert_a_plain_card(DeferredQuestion.objects.get(parked_task=task))

    def test_owner_kept_stops_record_a_card_on_routed_and_unrouted_runs(self) -> None:
        for kind, question, fact in (
            ("money_or_plan", "May I spend money on this service?", DENIED_COMMAND),
            ("irreversible", "May I delete work that exists on no remote?", DENIED_COMMAND),
            ("public_post", "May I send these words to a colleague in your name?", DENIED_COMMAND),
            ("credentials", "May I use an API token for the new service?", DENIED_COMMAND),
            ("credentials", "May I widen the credential's use to a new service?", "The request failed with a 403."),
        ):
            for usage in (_routed(), AttemptUsage()):
                with self.subTest(kind=kind, question=question, routed=usage.route_candidate_index is not None):
                    task = self._claimed(phase="scoping")

                    attempt = record_result_envelope(
                        task, owner_stop(question, kind, fact) | {"summary": "waiting"}, usage=usage
                    )

                    assert attempt.error == ""
                    card = DeferredQuestion.objects.get(parked_task=task)
                    assert card.evidence["decision"] == kind
                    assert_a_plain_card(card)

    def test_routed_coder_without_edits_records_each_owner_kept_card(self) -> None:
        for phase in ("coding", "debugging"):
            for kind, question in (
                ("money_or_plan", "May I spend money on this service?"),
                ("irreversible", "May I delete work that exists on no remote?"),
                ("public_post", "May I send these words to a colleague in your name?"),
                ("credentials", "May I use an API token for the new service?"),
            ):
                with self.subTest(phase=phase, kind=kind):
                    task = self._claimed(phase=phase)

                    attempt = record_result_envelope(
                        task, owner_stop(question, kind) | {"summary": "waiting"}, usage=_routed()
                    )

                    assert attempt.error == ""
                    assert_a_plain_card(DeferredQuestion.objects.get(parked_task=task))

    def test_refused_own_branch_push_fails_the_attempt_and_is_reopened_once(self) -> None:
        task = self._claimed(phase="debugging")
        question = "May I push the finished branch once more after the push round limit?"

        attempt = record_result_envelope(task, owner_stop(question, "public_post") | {"summary": "waiting"})

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.failure_kind == FailureKind.RESULT_SCHEMA_INVALID
        assert attempt.error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert "standing factory rule already decides" in attempt.error
        assert DeferredQuestion.objects.count() == 0
        assert requeue_transient_failed() == 1

    def test_quoted_push_gate_marker_does_not_fail_a_task(self) -> None:
        task = self._claimed(phase="testing")
        attempt = record_result_envelope(
            task,
            {
                "summary": "The log quoted venue_fault: push ownership gate had no usable GitHub credential",
                "tests_run": [{"name": "focused", "passed": True}],
                "tests_passed": 1,
                "tests_failed": 0,
            },
        )

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.failure_kind == ""

    def test_outage_death_fails_task_without_advancing_ticket(self) -> None:
        task = self._claimed()
        blob = {"summary": "Unable to connect to API", "files_modified": [{"path": "a.py", "action": "modified"}]}
        attempt = record_result_envelope(task, blob)
        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.ticket.state == Ticket.State.WORK_STARTED
        # The offending blob is persisted on the FAILED attempt for debuggability,
        # not discarded: a failure the operator cannot inspect is a dead end.
        assert attempt.result == blob
        assert attempt.error.startswith("outage_death:")

    def test_failed_attempt_persists_the_offending_result_blob(self) -> None:
        task = self._claimed()
        blob = {"summary": "nothing changed"}  # coding evidence refusal, no files_modified
        attempt = record_result_envelope(task, blob)
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.result == blob

    def test_outage_death_takes_precedence_over_evidence_gate(self) -> None:
        task = self._claimed()
        record_result_envelope(task, {"summary": "API Error: connection refused"})
        task.refresh_from_db()
        latest = task.attempts.order_by("-pk").first()
        assert task.status == Task.Status.FAILED
        assert latest is not None
        assert latest.error.startswith("outage_death:")

    def test_success_completes_and_stamps_usage(self) -> None:
        task = self._claimed()
        attempt = record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "a.py", "action": "modified"}]},
            usage=AttemptUsage(agent_session_id="sess", cost_usd=0.4, num_turns=3),
        )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.cost_usd == pytest.approx(0.4)
        assert attempt.num_turns == 3
        assert attempt.agent_session_id == "sess"

    def test_success_stamps_lane_when_supplied(self) -> None:
        task = self._claimed()
        attempt = record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "a.py", "action": "modified"}]},
            usage=AttemptUsage(lane=TaskAttempt.Lane.METERED),
        )
        assert attempt.lane == "metered"

    def test_lane_defaults_to_blank_when_not_supplied(self) -> None:
        task = self._claimed()
        attempt = record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "a.py", "action": "modified"}]},
        )
        assert attempt.lane == ""

    def test_success_stamps_reasoning_effort_and_skills(self) -> None:
        task = self._claimed()
        attempt = record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "a.py", "action": "modified"}]},
            usage=AttemptUsage(reasoning_effort="xhigh", skills_loaded=["t3:code", "t3:rules"]),
        )
        assert attempt.reasoning_effort == "xhigh"
        assert attempt.skills_loaded == ["t3:code", "t3:rules"]

    def test_reasoning_effort_and_skills_default_empty(self) -> None:
        task = self._claimed()
        attempt = record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "a.py", "action": "modified"}]},
        )
        assert attempt.reasoning_effort == ""
        assert attempt.skills_loaded == []

    def test_evidence_gate_fails_task(self) -> None:
        task = self._claimed()
        record_result_envelope(task, {"summary": "nothing changed"})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_unexpected_keys_fail_task(self) -> None:
        task = self._claimed()
        record_result_envelope(task, {"summary": "x", "bogus": True})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_failed_hand_record_keeps_its_source(self) -> None:
        task = self._claimed()
        attempt = record_result_envelope(
            task,
            {"summary": "nothing changed"},
            usage=AttemptUsage(recording_source="hand"),
        )
        assert attempt.result["recording_source"] == "hand"
        assert task.recorded_by_hand()


class TestLandingVerifiedCompletion(TestCase):
    """A coding result completes only when a commit actually landed (root-cause gate)."""

    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _claimed(self, *, phase: str = "coding") -> Task:
        ticket = Ticket.objects.create(
            short_description=_TITLE, role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED
        )
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        task = Task.objects.create(ticket=ticket, session=session, phase=phase)
        task.claim(claimed_by="loop-slot")
        return task

    def _attach_worktree(self, ticket: Ticket, *, commits_ahead: int, suffix: str = "") -> Path:
        repo_dir = self._tmp_path / f"repo-{ticket.pk}{suffix}"
        branch = f"feature-{ticket.pk}{suffix}"
        _init_repo_with_branch(repo_dir, branch=branch, commits_ahead=commits_ahead)
        Worktree.objects.create(
            ticket=ticket,
            repo_path=str(repo_dir),
            branch=branch,
            extra={"worktree_path": str(repo_dir)},
        )
        return repo_dir

    def _attach_unverifiable_worktree(self, ticket: Ticket) -> Path:
        repo_dir = self._tmp_path / f"unverifiable-{ticket.pk}"
        _init_repo_with_branch(repo_dir, branch=f"actual-{ticket.pk}", commits_ahead=0)
        Worktree.objects.create(
            ticket=ticket,
            repo_path=str(repo_dir),
            branch=f"unverifiable-{ticket.pk}",
            extra={"worktree_path": str(repo_dir)},
        )
        return repo_dir

    def test_unverifiable_sibling_worktree_still_completes_a_landed_run(self) -> None:
        task = self._claimed()
        self._attach_unverifiable_worktree(task.ticket)
        self._attach_worktree(task.ticket, commits_ahead=1)
        record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "f0.txt", "action": "created"}]},
        )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_salvage_skips_an_unverifiable_worktree(self) -> None:
        task = self._claimed()
        self._attach_unverifiable_worktree(task.ticket)
        self._attach_worktree(task.ticket, commits_ahead=1)
        attempt = record_result_envelope(task, {"summary": "committed in one repo, no envelope"})
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.result.get("files_modified") == [{"path": "f0.txt", "action": "modified"}]

    def test_files_modified_without_commit_is_refused(self) -> None:
        task = self._claimed()
        self._attach_worktree(task.ticket, commits_ahead=0)
        record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "a.py", "action": "modified"}]},
        )
        task.refresh_from_db()
        task.ticket.refresh_from_db()
        latest = task.attempts.order_by("-pk").first()
        assert task.status == Task.Status.FAILED
        assert task.ticket.state == Ticket.State.WORK_STARTED  # FSM did NOT advance
        assert latest is not None
        assert latest.error.startswith("landing_unverified:")

    def test_routed_coder_with_existing_worktree_keeps_owner_card(self) -> None:
        task = self._claimed()
        self._attach_worktree(task.ticket, commits_ahead=0)

        attempt = record_result_envelope(
            task,
            owner_stop("May I spend money on this service?", "money_or_plan") | {"summary": "waiting"},
            usage=_routed(),
        )

        assert attempt.error == ""
        assert_a_plain_card(DeferredQuestion.objects.get(parked_task=task))

    def test_a_plan_refused_at_coded_fails_the_attempt_as_plan_stale_with_no_success_row(self) -> None:
        task = self._claimed()
        Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.PLAN_RECORDED)
        PlanArtifact.objects.create(ticket=task.ticket, plan_text="legacy", recorded_by="op")
        self._attach_worktree(task.ticket, commits_ahead=1)

        attempt = record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "f0.txt", "action": "created"}]},
        )

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.PLAN_STALE
        assert list(task.attempts.values_list("pk", flat=True)) == [attempt.pk]
        assert attempt.error.startswith(PLAN_STALE_PREFIX)
        assert task.ticket.state == Ticket.State.PLAN_RECORDED

    def test_a_completion_refused_for_uncommitted_changes_fails_for_a_corrective_retry_and_keeps_them(self) -> None:
        task = self._claimed()
        repo_dir = self._attach_worktree(task.ticket, commits_ahead=1)
        refused = DirtyWorktreeError("Refusing the 'testing' transition: uncommitted tracked changes")

        def complete_then_find_the_checkout_dirty(*_args: object, **_kwargs: object) -> None:
            (repo_dir / "README.md").write_text("work not yet committed\n")
            raise refused

        with patch.object(Task, "complete", autospec=True, side_effect=complete_then_find_the_checkout_dirty):
            attempt = record_result_envelope(
                task,
                {"summary": "done", "files_modified": [{"path": "f0.txt", "action": "created"}]},
            )

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.RECORDING_REFUSED
        assert recovery_strategy(task.failure_kind) == "corrective_retry"
        assert attempt.error.startswith(DIRTY_CHECKOUT_PREFIX)
        assert "in 1 worktree(s)" in attempt.error
        assert task.ticket.state == Ticket.State.WORK_STARTED
        assert (repo_dir / "README.md").read_text() == "work not yet committed\n"

    def test_files_modified_with_real_commit_completes(self) -> None:
        task = self._claimed()
        self._attach_worktree(task.ticket, commits_ahead=1)
        record_result_envelope(
            task,
            {"summary": "done", "files_modified": [{"path": "f0.txt", "action": "created"}]},
        )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_evidence_refusal_with_committed_work_is_salvaged_and_completed(self) -> None:
        # The coder committed real work but omitted the files_modified
        # envelope. Rather than refuse and strand the branch, the recorder
        # synthesizes files_modified from the committed diff and COMPLETES.
        task = self._claimed()
        self._attach_worktree(task.ticket, commits_ahead=1)
        attempt = record_result_envelope(task, {"summary": "implemented but forgot the envelope"})
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        salvaged = attempt.result.get("files_modified")
        assert salvaged == [{"path": "f0.txt", "action": "modified"}]

    def test_evidence_refusal_without_commit_still_fails(self) -> None:
        # No committed work to salvage — the refusal stands (the transient
        # requeue sweep then gives the bounded corrective retry / escalates).
        task = self._claimed()
        self._attach_worktree(task.ticket, commits_ahead=0)
        record_result_envelope(task, {"summary": "did nothing, no envelope"})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_evidence_refusal_with_dirty_uncommitted_work_is_not_salvaged(self) -> None:
        # A commit exists but tracked changes are uncommitted: landing would
        # refuse, so there is nothing clean to salvage — the task fails.
        task = self._claimed()
        repo_dir = self._attach_worktree(task.ticket, commits_ahead=1)
        (repo_dir / "f0.txt").write_text("edited but not committed\n")
        record_result_envelope(task, {"summary": "half done"})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_salvage_skips_commitless_worktree_and_uses_the_committed_one(self) -> None:
        # A ticket with two clean worktrees, only one carrying a commit: the
        # salvage skips the commit-less one and synthesizes from the committed one.
        task = self._claimed()
        self._attach_worktree(task.ticket, commits_ahead=0)
        self._attach_worktree(task.ticket, commits_ahead=1, suffix="b")
        attempt = record_result_envelope(task, {"summary": "committed in one repo, no envelope"})
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.result.get("files_modified") == [{"path": "f0.txt", "action": "modified"}]

    def test_salvage_fails_closed_when_the_diff_read_errors(self) -> None:
        # A commit landed (landing passes) but the name-only diff read errors —
        # the salvage yields nothing rather than completing on unknowable work.
        task = self._claimed()
        self._attach_worktree(task.ticket, commits_ahead=1)
        with patch("teatree.agents.coding_result_salvage.git.run", side_effect=OSError("boom")):
            record_result_envelope(task, {"summary": "committed but diff read broke"})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED


_READ = {"source_reads": [{"url": NEWS_SOURCES[0].url, "read": True}]}


def _news_file_candidate(**overrides: object) -> dict[str, object]:
    candidate: dict[str, object] = {
        "title": "Agent evals",
        "url": "https://ex.com/a",
        "rationale": "Improve eval coverage",
        "action": "file",
        "backlog_checked": True,
        "base_red": False,
        "duplicate_of": "",
        "ticket_title": "Add agent eval coverage",
        "ticket_body": "The agent eval coverage is missing this pattern.",
    }
    return candidate | overrides


class TestScanningNewsEnvelopeChannel(TestCase):
    """A shell-denied scanning_news agent hands candidates back through the envelope."""

    def _record(self, task: Task, result: AgentResultBlob) -> TaskAttempt:
        with self.captureOnCommitCallbacks(execute=True):
            return record_result_envelope(task, result)

    def _claimed(self) -> Task:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, overlay="acme")
        session = Session.objects.create(ticket=ticket, agent_id="scanning_news")
        task = Task.objects.create(ticket=ticket, session=session, phase="scanning_news")
        task.claim(claimed_by="loop-slot")
        return task

    @patch("teatree.core.models.pending_article_suggestion.check_url")
    def test_article_suggestions_round_trip_to_settled_rows(self, check_url: object) -> None:
        check_url.return_value = UrlCheckResult(url="", status=UrlCheckStatus.OK, http_status=200)
        task = self._claimed()
        self._record(
            task,
            {
                **_READ,
                "summary": "2 candidates",
                "article_suggestions": [
                    {"title": "A", "url": "https://ex.com/a", "rationale": "why a"},
                    {"title": "B", "url": "https://ex.com/b", "rationale": "why b"},
                ],
            },
        )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        rows = PendingArticleSuggestion.objects.all()
        assert rows.count() == 2
        assert set(rows.values_list("url", flat=True)) == {"https://ex.com/a", "https://ex.com/b"}
        assert {row.overlay for row in rows} == {"acme"}
        assert {row.status for row in rows} == {PendingArticleSuggestion.Status.DROPPED}

    @patch("teatree.agents.reactive_envelope_recorders.notify_user")
    @patch("teatree.core.models.pending_article_suggestion.check_url")
    def test_a_repeated_news_scan_leaves_one_admin_decision_per_relevant_article(
        self, check_url: MagicMock, notify: MagicMock
    ) -> None:
        check_url.return_value = UrlCheckResult(url="", status=UrlCheckStatus.OK, http_status=200)
        candidates = [
            _news_file_candidate(),
            _news_file_candidate(url="https://ex.com/b", ticket_title="Measure retry delays"),
            _news_file_candidate(url="https://ex.com/c", base_red=True),
        ]
        for _ in range(2):
            self._record(self._claimed(), {**_READ, "article_suggestions": candidates})
        assert list(PendingArticleSuggestion.objects.order_by("url").values_list("status", flat=True)) == [
            PendingArticleSuggestion.Status.PENDING,
            PendingArticleSuggestion.Status.PENDING,
            PendingArticleSuggestion.Status.DROPPED,
        ]
        cards = DeferredQuestion.pending().filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        assert cards.count() == 2
        assert cards.values("dedupe_marker").distinct().count() == 2

    @patch("teatree.agents.reactive_envelope_recorders.notify_user")
    @patch("teatree.core.models.pending_article_suggestion.check_url")
    def test_an_admin_can_decline_a_candidate_and_a_duplicate_gets_no_card(
        self, check_url: MagicMock, notify: MagicMock
    ) -> None:
        check_url.return_value = UrlCheckResult(url="", status=UrlCheckStatus.OK, http_status=200)
        candidates = [
            _news_file_candidate(),
            _news_file_candidate(url="https://ex.com/b", duplicate_of="https://example.com/issues/12"),
        ]
        self._record(self._claimed(), {**_READ, "article_suggestions": candidates})
        card = DeferredQuestion.objects.get()
        card.apply_answer("Pass on it", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        apply_answered(question_ids=[card.pk])
        assert list(PendingArticleSuggestion.objects.order_by("url").values_list("status", flat=True)) == [
            PendingArticleSuggestion.Status.REJECTED,
            PendingArticleSuggestion.Status.DROPPED,
        ]

    @patch("teatree.agents.reactive_envelope_recorders.notify_user")
    @patch("teatree.agents.reactive_envelope_recorders._resolved_code_host")
    @patch("teatree.core.models.pending_article_suggestion.check_url")
    def test_an_admin_can_keep_a_fitting_news_idea_without_filing_an_issue(
        self, check_url: MagicMock, code_host: MagicMock, notify: MagicMock
    ) -> None:
        check_url.return_value = UrlCheckResult(url="", status=UrlCheckStatus.OK, http_status=200)
        self._record(
            self._claimed(),
            {**_READ, "summary": "one fitting idea", "article_suggestions": [_news_file_candidate()]},
        )
        row = PendingArticleSuggestion.objects.get()
        card = DeferredQuestion.objects.get()
        assert row.status == PendingArticleSuggestion.Status.PENDING
        assert row.decided_at is None
        assert "https://ex.com/a" in str(card.evidence)
        assert "Add agent eval coverage" in str(card.evidence)
        assert "Pending" in notify.call_args.args[0]
        card.apply_answer("Keep the idea", resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
        assert apply_answered(question_ids=[card.pk]) == 1
        assert apply_answered(question_ids=[card.pk]) == 0
        row.refresh_from_db()
        assert row.status == PendingArticleSuggestion.Status.APPROVED
        assert row.issue_url == ""
        assert row.decided_at is not None
        code_host.assert_not_called()
        notify.assert_called_once()

    @patch("teatree.core.models.pending_article_suggestion.check_url")
    def test_news_scan_drops_red_base_without_filing_or_card(self, check_url: MagicMock) -> None:
        check_url.return_value = UrlCheckResult(url="", status=UrlCheckStatus.OK, http_status=200)
        self._record(
            self._claimed(),
            {
                **_READ,
                "summary": "base already red",
                "article_suggestions": [_news_file_candidate(base_red=True)],
            },
        )
        row = PendingArticleSuggestion.objects.get()
        assert row.status == PendingArticleSuggestion.Status.DROPPED
        assert row.decision_reason == "The proposed check is already red or its base state is unknown"
        assert DeferredQuestion.objects.count() == 0

    @patch("teatree.agents.reactive_envelope_recorders.notify_user")
    @patch("teatree.core.models.pending_article_suggestion.check_url")
    def test_news_scan_drops_incomplete_filing_evidence(self, check_url: MagicMock, notify: MagicMock) -> None:
        check_url.return_value = UrlCheckResult(url="", status=UrlCheckStatus.OK, http_status=200)
        cases = (
            ("unchecked", {"backlog_checked": False}, "backlog"),
            ("unknown-base", {"base_red": None}, "base"),
            ("no-draft", {"ticket_body": ""}, "draft"),
            ("declined", {"action": "drop", "decision_reason": "no scoped benefit"}, "no scoped benefit"),
        )
        for suffix, overrides, reason in cases:
            with self.subTest(suffix=suffix):
                item = _news_file_candidate(url=f"https://ex.com/{suffix}", **overrides)
                self._record(self._claimed(), {**_READ, "summary": "settled", "article_suggestions": [item]})
                row = PendingArticleSuggestion.objects.get(url=item["url"])
                assert row.status == PendingArticleSuggestion.Status.DROPPED
                assert reason in row.decision_reason
        assert notify.call_count == len(cases)

    @patch("teatree.agents.reactive_envelope_recorders.notify_user")
    @patch("teatree.core.models.pending_article_suggestion.check_url")
    def test_new_candidate_records_settled_row_and_one_digest_without_question(
        self, check_url: MagicMock, notify: MagicMock
    ) -> None:
        check_url.return_value = UrlCheckResult(url="", status=UrlCheckStatus.OK, http_status=200)
        task = self._claimed()
        self._record(
            task,
            {
                **_READ,
                "summary": "1 candidate",
                "article_suggestions": [{"title": "Agent evals", "url": "https://ex.com/a", "rationale": "why"}],
            },
        )
        row = PendingArticleSuggestion.objects.get()
        assert row.status == PendingArticleSuggestion.Status.DROPPED
        assert row.url == "https://ex.com/a"
        assert DeferredQuestion.objects.count() == 0
        notify.assert_called_once()
        assert notify.call_args.kwargs["idempotency_key"] == f"news-digest:{task.pk}"

    @patch("teatree.agents.reactive_envelope_recorders.notify_user")
    @patch("teatree.core.models.pending_article_suggestion.check_url")
    def test_later_scan_of_same_url_records_no_new_row_and_says_nothing_new(
        self, check_url: MagicMock, notify: MagicMock
    ) -> None:
        check_url.return_value = UrlCheckResult(url="", status=UrlCheckStatus.OK, http_status=200)
        blob = {
            **_READ,
            "summary": "1",
            "article_suggestions": [{"title": "A", "url": "https://ex.com/a", "rationale": "w"}],
        }
        self._record(self._claimed(), blob)
        self._record(self._claimed(), blob)
        assert PendingArticleSuggestion.objects.count() == 1
        assert DeferredQuestion.objects.count() == 0
        assert "nothing new" in notify.call_args_list[-1].args[0]

    def test_summary_only_scanning_news_is_refused(self) -> None:
        task = self._claimed()
        self._record(task, {"summary": "nothing found today"})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert PendingArticleSuggestion.objects.count() == 0

    def test_url_less_suggestions_fail_the_task_persisting_nothing(self) -> None:
        # The gate must refuse a nonempty-but-url-less hand-back the recorder
        # would drop entirely — not complete the task over zero persisted rows.
        task = self._claimed()
        self._record(task, {**_READ, "summary": "found 1", "article_suggestions": [{"title": "no url"}]})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert PendingArticleSuggestion.objects.count() == 0


class TestTriageAssessingEnvelopeChannel(TestCase):
    """A shell-denied triage_assessing agent hands recommendations back through the envelope."""

    def _claimed(self) -> Task:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, overlay="acme")
        session = Session.objects.create(ticket=ticket, agent_id="triage_assessing")
        task = Task.objects.create(ticket=ticket, session=session, phase="triage_assessing")
        task.claim(claimed_by="loop-slot")
        return task

    def test_recommendations_round_trip_to_pending_rows_without_an_owner_question(self) -> None:
        task = self._claimed()
        record_result_envelope(
            task,
            {
                "summary": "2 assessed",
                "triage_recommendations": [
                    {"issue_url": "https://ex.com/1", "verdict": "close", "rationale": "dupe"},
                    {"issue_url": "https://ex.com/2", "verdict": "keep", "rationale": "still valid"},
                ],
            },
        )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        rows = PendingTriageRecommendation.objects.all()
        assert rows.count() == 2
        assert set(rows.values_list("issue_url", flat=True)) == {"https://ex.com/1", "https://ex.com/2"}
        assert {row.overlay for row in rows} == {"acme"}
        assert {row.status for row in rows} == {PendingTriageRecommendation.Status.PENDING}
        assert not DeferredQuestion.objects.exists()

    def test_summary_only_triage_assessing_is_refused(self) -> None:
        task = self._claimed()
        record_result_envelope(task, {"summary": "assessed nothing"})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert PendingTriageRecommendation.objects.count() == 0
        assert DeferredQuestion.objects.count() == 0

    def test_url_less_recommendations_fail_the_task_persisting_nothing(self) -> None:
        task = self._claimed()
        record_result_envelope(task, {"summary": "one", "triage_recommendations": [{"verdict": "close"}]})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert PendingTriageRecommendation.objects.count() == 0
        assert DeferredQuestion.objects.count() == 0

    def test_unknown_verdict_recommendations_fail_the_task_persisting_nothing(self) -> None:
        # The recorder drops an unknown verdict fail-closed; the gate matches, so a
        # hand-back the recorder would drop entirely fails the task, not completes it.
        task = self._claimed()
        record_result_envelope(
            task, {"summary": "one", "triage_recommendations": [{"issue_url": "https://ex.com/9", "verdict": "nuke"}]}
        )
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert PendingTriageRecommendation.objects.count() == 0
        assert DeferredQuestion.objects.count() == 0


class TestAnsweringEnvelopeChannel(TestCase):
    """A shell-denied answering agent hands its draft back for approval-gated posting."""

    def _claimed(self) -> Task:
        ticket = Ticket.objects.create(
            short_description=_TITLE, role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, overlay="acme"
        )
        session = Session.objects.create(ticket=ticket, agent_id="answering")
        task = Task.objects.create(ticket=ticket, session=session, phase="answering")
        task.claim(claimed_by="loop-slot")
        return task

    def test_answer_draft_routes_to_a_deferred_question(self) -> None:
        task = self._claimed()
        with self.captureOnCommitCallbacks(execute=True):
            record_result_envelope(
                task,
                {"summary": "drafted", "answer": {"text": "Here is the reply.", "thread_ref": "C123/168.9"}},
            )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        question = DeferredQuestion.objects.get()
        assert question.parked_task_id == task.pk
        assert question.is_pending
        assert question.evidence["decision"] == "public_post"
        text = assert_a_plain_card(question, "C123/168.9")
        assert "> Here is the reply." in text
        assert text.index("*Post it* (recommended)") < text.index("*Do not post*")

    def test_summary_only_answering_is_refused(self) -> None:
        task = self._claimed()
        record_result_envelope(task, {"summary": "drafted but not returned"})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.count() == 0

    def test_text_less_answer_fails_the_task_persisting_nothing(self) -> None:
        # A draft with only a thread_ref persists no DeferredQuestion, so the gate
        # must refuse it rather than complete over a dropped reply.
        task = self._claimed()
        record_result_envelope(task, {"summary": "drafted", "answer": {"thread_ref": "C1/1.0"}})
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.count() == 0


class TestOwnerDmAnsweringRepliesInThread(TestCase):
    """An owner-DM answering task SENDS the reply in-thread, never the defer gate.

    In ``autonomous_away`` an inbound owner DM gets its answer, never an
    "Approve this drafted reply?" question. Answering the owner is not a post on the owner's behalf, so it must never
    route through the away/approval defer gate — the reply is posted directly,
    threaded under the owner's own message, regardless of availability.
    """

    def _owner_dm_task(self, *, channel: str = "D0OWNER", slack_ts: str = "1784474000.000100") -> Task:
        ticket = Ticket.objects.create(
            short_description=_TITLE,
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
            overlay="acme",
            extra={"slack_answer": {"channel": channel, "slack_ts": slack_ts, "question": "test"}},
        )
        session = Session.objects.create(ticket=ticket, agent_id="answering")
        task = Task.objects.create(ticket=ticket, session=session, phase="answering")
        task.claim(claimed_by="loop-slot")
        return task

    def test_owner_dm_reply_is_posted_in_thread_not_deferred(self) -> None:
        channel, slack_ts = "D0OWNER", "1784474000.000100"
        task = self._owner_dm_task(channel=channel, slack_ts=slack_ts)
        PendingChatInjection.objects.create(overlay="acme", channel=channel, slack_ts=slack_ts, text="test")
        backend = MagicMock()
        backend.post_reply.return_value = {"ok": True, "ts": "1784475000.000100"}
        with (
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend),
            self.captureOnCommitCallbacks(execute=True),
        ):
            record_result_envelope(
                task,
                {"summary": "drafted", "answer": {"text": "Got it, working.", "thread_ref": ""}},
            )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        # Sent directly, threaded under the OWNER's message ts (authoritative
        # ticket coordinates, not the advisory agent-returned thread_ref).
        backend.post_reply.assert_called_once_with(channel=channel, ts=slack_ts, text="Got it, working.")
        # Never parked behind the away/approval defer gate.
        assert DeferredQuestion.objects.count() == 0
        # The owner-question row records that the agent personally replied.
        assert PendingChatInjection.objects.get().answered_at is not None

    def test_rolling_back_the_attempt_does_not_send_an_owner_reply(self) -> None:
        task = self._owner_dm_task()
        backend = MagicMock()
        backend.post_reply.return_value = {"ok": True, "ts": "1784475000.000100"}
        with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend), transaction.atomic():
            record_result_envelope(task, {"summary": "done", "answer": {"text": "Got it."}})
            transaction.set_rollback(True)

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert not task.attempts.exists()
        backend.post_reply.assert_not_called()

    def test_the_recovery_sweep_delivers_a_committed_answer_once(self) -> None:
        task = self._owner_dm_task()
        backend = MagicMock()
        backend.post_reply.return_value = {"ok": True, "ts": "1784475000.000100"}
        with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend):
            attempt = record_result_envelope(task, {"summary": "done", "answer": {"text": "Got it."}})
            backend.post_reply.assert_not_called()
            assert recover_result_effects() == 1
            assert recover_result_effects() == 0

        backend.post_reply.assert_called_once()
        attempt.refresh_from_db()
        assert attempt.pending_effects is None

    def test_failed_post_falls_back_to_the_approval_gate_losing_nothing(self) -> None:
        task = self._owner_dm_task()
        backend = MagicMock()
        backend.post_reply.return_value = {"ok": False, "error": "channel_not_found"}
        with (
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend),
            self.captureOnCommitCallbacks(execute=True),
        ):
            record_result_envelope(
                task,
                {"summary": "drafted", "answer": {"text": "Got it.", "thread_ref": ""}},
            )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        # A Slack failure must not drop the reply: it falls back to the on-behalf gate.
        assert DeferredQuestion.objects.get().parked_task_id == task.pk

    def test_non_owner_answering_still_uses_the_approval_gate(self) -> None:
        # No slack_answer context (an on-behalf colleague/channel reply): the
        # approval gate is unchanged.
        ticket = Ticket.objects.create(
            short_description=_TITLE, role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, overlay="acme"
        )
        session = Session.objects.create(ticket=ticket, agent_id="answering")
        task = Task.objects.create(ticket=ticket, session=session, phase="answering")
        task.claim(claimed_by="loop-slot")
        with (
            patch("teatree.core.backend_factory.messaging_from_overlay") as resolve,
            self.captureOnCommitCallbacks(execute=True),
        ):
            record_result_envelope(
                task,
                {"summary": "drafted", "answer": {"text": "On behalf reply.", "thread_ref": "C9/1.0"}},
            )
            resolve.assert_not_called()
        assert DeferredQuestion.objects.get().parked_task_id == task.pk


class TestDirectiveInterpretationEnvelopeChannel(TestCase):
    """A shell-denied directive interpreter hands its sketch back through the envelope."""

    def _dispatched_task(self) -> tuple[Directive, Task]:
        directive = Directive.objects.capture("max 1 MR per repo for overlay X", source=Directive.Source.CLI)
        row = DirectiveDispatch.enqueue(directive=directive, contract="c")
        assert row is not None
        assert row.task is not None
        return directive, row.task

    def test_a_returned_sketch_completes_the_task_and_records_it(self) -> None:
        directive, task = self._dispatched_task()
        record_result_envelope(
            task,
            {
                "summary": "interpreted",
                "directive_interpretation": {"constraint_statement": "at most 1 open PR", "sketch": _valid_sketch()},
            },
            phase="directive_interpreting",
        )
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        directive.refresh_from_db()
        assert directive.state == Directive.State.INTERPRETED
        assert directive.sketch is not None

    def test_an_invalid_sketch_fails_the_task_recording_no_garbage(self) -> None:
        directive, task = self._dispatched_task()
        record_result_envelope(
            task,
            {"summary": "x", "directive_interpretation": {"sketch": _valid_sketch(rejected_alternatives=[])}},
            phase="directive_interpreting",
        )
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        directive.refresh_from_db()
        assert directive.state == Directive.State.CAPTURED
