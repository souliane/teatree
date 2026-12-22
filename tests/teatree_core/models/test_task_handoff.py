"""``record_deferred_question`` audience classification (headless needs-input park).

A headless agent that STOPS with ``needs_user_input`` because its session was
dispatched without the shell / ``gh`` / toolset its own work needs is reporting a
DISPATCH fault, not asking the owner a question. That self-report must be recorded
``INTERNAL`` (logged / statusline-only, never DM'd) — the exact owner-DM leak this
guards reached the owner as "*Pending question* … This session lacks any
shell/write tool …" from a scanning-news park, the recurring architectural-review
daemon, and — after the first fix shipped — two review-phase parks that
reported the same fault by its consequence/symptom instead ("launched without
Bash/Edit/Write/Agent tool access, so I cannot inspect the PR diff", #201; "no
shell, TaskGet/TaskList returned nothing"). The classifier is
phase-independent, so it covers every such phase. Only a reason that names an owner
decision (``user_input_kind``) is an owner question.
"""

import dataclasses
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db.models import QuerySet
from django.test import TestCase
from django.utils import timezone

from teatree.agents.session_lineage import resume_session_id
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind, action_marker
from teatree.core.models import DeferredQuestion, IssuedSession, PullRequest, Session, Task, TaskAttempt, Ticket
from teatree.core.models.errors import NoPlanArtifactError, TaskMintRefusedError
from teatree.core.models.task_handoff import (
    RESUME_ANSWER_PREFIX,
    RESUME_CONTINUATION_CLAUSE,
    dispatch_reason,
    record_deferred_question,
    resume_on_answer,
    schedule_card_discussion,
    schedule_resume,
)
from teatree.core.models.task_operator_pause import release_operator_pause
from teatree.core.owner_question_message import render_text
from teatree.utils.url_slug import slack_conversation_anchor
from tests._owner_channel import OWNER_CARD, admin_channel_set, answer_on_slack, owner_stop, tap_on_slack
from tests.factories import planned_ticket


class TestOperatorPause(TestCase):
    def test_a_newer_non_pause_attempt_keeps_the_gate_closed(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            status=Task.Status.PENDING,
            not_before=timezone.now() + timedelta(days=1),
        )
        TaskAttempt.objects.create(task=task, error="operator_paused: paused by the operator")
        TaskAttempt.objects.create(task=task, error="worker restarted")

        assert not release_operator_pause(task)
        task.refresh_from_db()
        assert task.not_before is not None

    def test_resume_releases_the_gate_and_the_task_continues_its_own_conversation(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            status=Task.Status.PENDING,
            not_before=timezone.now() + timedelta(days=3650),
            session_continuation=Task.SessionContinuation.SELF,
        )
        IssuedSession.objects.create(session_id="0f1e2d3c-4b5a-4968-8776-655443322110", task=task)
        TaskAttempt.objects.create(
            task=task,
            error="operator_paused: paused by the operator",
            agent_session_id="0f1e2d3c-4b5a-4968-8776-655443322110",
        )

        assert release_operator_pause(task)
        task.refresh_from_db()
        assert task.not_before is None
        assert task.status == Task.Status.PENDING
        assert resume_session_id(task) == "0f1e2d3c-4b5a-4968-8776-655443322110"
        assert not release_operator_pause(task)
        assert Task.objects.count() == 1


class TestRecordDeferredQuestionAudience(TestCase):
    def _headless_task_with_reason(
        self, reason: str, *, phase: str = "scanning_news", kind: str = "", checked: tuple[str, ...] = ()
    ) -> Task:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, short_description="The widget rollout")
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        task = Task.objects.create(ticket=ticket, session=session, phase=phase)
        result = owner_stop(reason, kind, *checked) if kind else {"needs_user_input": True, "user_input_reason": reason}
        TaskAttempt.objects.create(task=task, result=result)
        return task

    def test_tool_lack_self_report_is_recorded_internal(self) -> None:
        task = self._headless_task_with_reason(
            "This session lacks any shell/write tool (no Bash, no Write/Edit, no gh) needed to "
            "run `manage.py shell -c record_candidate`, dedupe-check via `gh issue list`, or "
            "post the Slack DM per t3:scanning-news."
        )
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_needs_standard_toolset_hand_off_is_internal(self) -> None:
        task = self._headless_task_with_reason(
            "I cannot proceed — this must be picked up by a session with the standard toolset."
        )
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_architectural_review_tool_lack_self_report_is_internal(self) -> None:
        # The classifier is phase-independent, so a recurring architectural-review
        # self-report of missing tools stays INTERNAL.
        task = self._headless_task_with_reason(
            "This session lacks shell (Bash/PowerShell), file-write (Write/Edit), and teatree MCP "
            "tools, and has no accessible checkout of the teatree repo. The architectural-review "
            "ticket requires inspecting git log/PR state, reading and potentially editing "
            "src/teatree, and running `t3 tool verify-gates` — none of which are possible here.",
            phase="architectural_review",
        )
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_review_no_tool_access_self_report_is_internal(self) -> None:
        # A reviewing park stays internal when the reason reports its consequence
        # code changes", "run the required verify-gates") and its remedy ("relaunched
        # with full tool access") rather than the bare "no shell".
        task = self._headless_task_with_reason(
            "This session was launched without Bash/Edit/Write/Agent tool access, so I cannot "
            "inspect the PR diff locally, make code changes, or run the required "
            "`t3 tool verify-gates` green-proof, nor post the adversarial review comment via "
            "`gh pr comment`. Need either the session relaunched with full tool access, or explicit "
            "guidance on how to proceed read-only.",
            phase="reviewing",
        )
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_review_no_task_context_self_report_is_internal(self) -> None:
        # A reviewing park stays internal when the missing capability is reported as its symptom
        # dispatch fault the owner must never be asked to compensate for.
        task = self._headless_task_with_reason(
            "Ticket 187's body/state and the full Slack thread weren't available in this phase "
            "(no shell, TaskGet/TaskList returned nothing for it), so I can't confirm what concrete "
            "action is being asked about beyond a generic acknowledgment.",
            phase="reviewing",
        )
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_internal_self_report_is_excluded_from_owner_dm_drain(self) -> None:
        # The audience is not cosmetic: an INTERNAL row must never enter the owner DM
        # drain (``unmirrored_pending`` filters to ADMIN_QUESTION), so the leak the
        # reports caused cannot recur even once recorded.
        task = self._headless_task_with_reason(
            "This session was launched without Bash/Edit/Write/Agent tool access, so I cannot "
            "inspect the PR diff or run the required verify-gates green-proof.",
            phase="reviewing",
        )
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.pk not in {r.pk for r in DeferredQuestion.unmirrored_pending()}

    def test_a_question_naming_no_owner_decision_is_internal(self) -> None:
        task = self._headless_task_with_reason("Should I merge PR #7 now, or wait for the release branch to cut first?")
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_a_named_owner_decision_reaches_the_owner(self) -> None:
        task = self._headless_task_with_reason(
            "Should I block the review on the missing migration, or accept it and file a follow-up?",
            phase="reviewing",
            kind="architecture",
            checked=("the ticket names neither option",),
        )
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION

    def test_declared_kind_with_checked_records_owner_row(self) -> None:
        task = self._headless_task_with_reason(
            "The deploy token expired; mint a new one?",
            kind="credentials",
            checked=("The vault holds no deploy token.",),
        )
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert row.evidence["decision"] == "credentials"
        assert row.evidence["checked"] == ["The vault holds no deploy token."]
        assert row.evidence["blocker"] == OWNER_CARD.blocker

    def test_an_unknown_kind_names_no_owner_decision(self) -> None:
        task = self._headless_task_with_reason("The gate refused the push.", phase="reviewing", kind="gate_refusal")
        row = record_deferred_question(task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_two_tickets_with_an_identical_kindless_stop_each_get_their_own_row(self) -> None:
        # A plain internal held stop (card=None) must dedupe per TICKET, not globally — two
        # unrelated tickets hitting the same reason text are not the same question.
        reason = "The merge gate refused the push; how should I proceed?"
        first_task = self._headless_task_with_reason(reason)
        second_task = self._headless_task_with_reason(reason)

        first_row = record_deferred_question(first_task)
        second_row = record_deferred_question(second_task)

        assert first_row.pk != second_row.pk
        assert first_row.parked_task_id == first_task.pk
        assert second_row.parked_task_id == second_task.pk


class TestAHeadlessStopReachesTheOwnerOnlyForAnOwnerDecision(TestCase):
    """A kind-less stop is recorded internal and resumes nothing; only an owner-channel answer resumes."""

    def _stopped(self, ticket: Ticket, reason: str, *, kind: str = "") -> Task:
        if not ticket.short_description:
            ticket.short_description = "The widget rollout"
            ticket.save(update_fields=["short_description"])
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        result = owner_stop(reason, kind) if kind else {"needs_user_input": True, "user_input_reason": reason}
        TaskAttempt.objects.create(task=task, result=result)
        task.complete()
        return task

    def test_kindless_stop_records_internal_and_mints_no_task(self) -> None:
        task = self._stopped(planned_ticket(), "The merge gate refused the push; how should I proceed?")

        assert not Task.objects.exclude(pk=task.pk).exists()
        row = DeferredQuestion.objects.get(parked_task=task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.is_pending
        assert row.resolved_via == DeferredQuestion.ResolvedVia.UNRESOLVED

    def test_a_tool_lack_self_report_is_never_resumed(self) -> None:
        task = self._stopped(planned_ticket(), "This session lacks any shell tool (no Bash), so I cannot inspect it.")

        assert not task.child_tasks.exists()
        assert DeferredQuestion.objects.get().is_pending

    def test_a_credentials_stop_asks_the_owner_and_queues_nothing(self) -> None:
        task = self._stopped(planned_ticket(), "The deploy token expired; mint a new one?", kind="credentials")

        assert not task.child_tasks.exists()
        row = DeferredQuestion.objects.get()
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert row.is_pending

    def test_a_stop_on_a_ticket_with_an_open_merge_request_names_it_and_a_tap_resumes_the_task(self) -> None:
        ticket = planned_ticket(issue_url="https://github.com/acme/widgets/issues/71", short_description="Keep rates")
        url = "https://github.com/acme/widgets/pull/72"
        PullRequest.objects.create(ticket=ticket, url=url, repo="acme/widgets", iid="72")
        task = self._stopped(ticket, "The deploy token expired; mint a new one?", kind="credentials")

        row = DeferredQuestion.objects.get(parked_task=task)
        ref_line, subject_line = render_text(row).splitlines()[:2]
        assert ref_line.startswith("ref: question ")
        assert subject_line == f"<{url}|Keep rates>"
        with admin_channel_set():
            assert tap_on_slack(row, OWNER_CARD.options[0].label)
        assert task.child_tasks.count() == 1

    def test_a_stop_while_reviewing_a_colleagues_merge_request_is_kept_for_the_factory(self) -> None:
        reviewer = Ticket.objects.create(issue_url="https://github.com/acme/widgets/pull/73", role=Ticket.Role.REVIEWER)

        task = self._stopped(reviewer, "May I approve this merge request?", kind="architecture")

        row = DeferredQuestion.objects.get(parked_task=task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert not DeferredQuestion.owner_pending().exists()

    def test_sticky_hit_resumes_only_on_owner_channel_answer(self) -> None:
        reason = "The deploy token expired; mint a new one?"
        via = DeferredQuestion.ResolvedVia
        for channel in (via.SLACK, via.LOCAL, via.AGENT, via.STALE):
            with self.subTest(channel=channel):
                ticket = planned_ticket()
                first = self._stopped(ticket, reason, kind="credentials")
                row = DeferredQuestion.objects.get(parked_task=first)
                if channel == via.STALE:
                    row.mark_stale("the token rotated on its own")
                else:
                    row.apply_answer("use the vault entry", resolved_via=channel)

                second = self._stopped(ticket, reason, kind="credentials")

                assert DeferredQuestion.objects.filter(parked_task__ticket=ticket).count() == 1
                resumed = [child.execution_reason for child in second.child_tasks.all()]
                assert resumed == ([f"{RESUME_ANSWER_PREFIX} use the vault entry."] if channel == via.SLACK else [])
                assert not first.child_tasks.exists()

    def test_a_cosmetic_rewording_of_a_dismissed_owner_stop_is_not_asked_again(self) -> None:
        for variant in ("the deploy token expired; mint a new one?", "The deploy token  expired;  mint a new one? "):
            with self.subTest(variant=variant):
                ticket = planned_ticket()
                first = self._stopped(ticket, "The deploy token expired; mint a new one?", kind="credentials")
                DeferredQuestion.objects.get(parked_task=first).mark_stale("withdrawn by the age ladder")

                self._stopped(ticket, variant, kind="credentials")

                assert DeferredQuestion.objects.filter(parked_task__ticket=ticket).count() == 1
                assert not DeferredQuestion.unmirrored_pending().exists()

    def test_a_different_reason_after_a_dismissed_owner_stop_is_asked(self) -> None:
        ticket = planned_ticket()
        first = self._stopped(ticket, "The deploy token expired; mint a new one?", kind="credentials")
        DeferredQuestion.objects.get(parked_task=first).mark_stale("withdrawn by the age ladder")

        second = self._stopped(ticket, "Which vault holds the signing key?", kind="credentials")

        assert [row.parked_task_id for row in DeferredQuestion.unmirrored_pending()] == [second.pk]


class TestARowStampedBeforeTheClauseMovedOutOfStorage(TestCase):
    """The queue holds resumes whose stored reason still has the clause inline — both cases apply.

    Composing onto one of those blindly would say it twice; leaving them alone would exempt the
    very rows already in flight from the rule the change exists to enforce.
    """

    _LEGACY = f"{RESUME_ANSWER_PREFIX} postgres-1. {RESUME_CONTINUATION_CLAUSE}"

    def _task(self, continuation: str) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        return Task.objects.create(
            ticket=ticket, session=session, execution_reason=self._LEGACY, session_continuation=continuation
        )

    def test_a_resumed_dispatch_is_told_to_continue_exactly_once(self) -> None:
        reason = dispatch_reason(self._task(Task.SessionContinuation.PARENT))

        assert reason.count(RESUME_CONTINUATION_CLAUSE) == 1
        assert "postgres-1" in reason

    def test_a_fresh_dispatch_has_the_stored_clause_taken_off(self) -> None:
        reason = dispatch_reason(self._task(Task.SessionContinuation.FRESH))

        assert RESUME_CONTINUATION_CLAUSE not in reason
        assert "postgres-1" in reason


class TestResumeNeedsAPlan(TestCase):
    def test_existing_child_cannot_resume_a_conversation_build_task(self) -> None:
        ticket = Ticket.objects.create(issue_url=slack_conversation_anchor(channel="D1", slack_ts="1.0"))
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding", parent_task=parked
        )

        with pytest.raises(TaskMintRefusedError, match="conversation_ticket"):
            schedule_resume(parked, answer="continue")

    def test_a_card_discussion_cannot_mint_a_conversation_build_task(self) -> None:
        ticket = Ticket.objects.create(issue_url=slack_conversation_anchor(channel="D1", slack_ts="1.0"))
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

        with pytest.raises(TaskMintRefusedError, match="conversation_ticket"):
            schedule_card_discussion(parked, event_id="one", message="Show me the rule")

        assert not parked.child_tasks.exists()

    def test_resuming_an_implementing_task_on_an_unplanned_ticket_is_refused(self) -> None:
        ticket = Ticket.objects.create()
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

        with pytest.raises(NoPlanArtifactError, match="plan_missing"):
            schedule_resume(parked, answer="use postgres-1")

        assert not parked.child_tasks.exists()

    def test_a_non_implementing_parked_task_still_resumes(self) -> None:
        ticket = Ticket.objects.create()
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")

        assert schedule_resume(parked, answer="scope it to X").phase == "planning"


class TestCardDiscussionContinuation(TestCase):
    def test_claim_between_read_and_append_preserves_running_discussion_prompt(self) -> None:
        ticket = planned_ticket()
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        discussion = schedule_card_discussion(parked, event_id="one", message="Show me the rule")
        prompt = discussion.execution_reason
        original_first = QuerySet.first
        claimed = False

        def claim_after_read(queryset: QuerySet[Task]) -> Task | None:
            nonlocal claimed
            row = original_first(queryset)
            if isinstance(row, Task) and row.pk == discussion.pk and not claimed:
                Task.objects.filter(pk=discussion.pk).update(status=Task.Status.CLAIMED)
                claimed = True
            return row

        with patch.object(QuerySet, "first", claim_after_read):
            next_discussion = schedule_card_discussion(parked, event_id="two", message="Explain the exception")

        assert claimed
        assert next_discussion.pk != discussion.pk
        assert Task.objects.get(pk=discussion.pk).execution_reason == prompt
        assert "Explain the exception" in next_discussion.execution_reason

    def test_claimed_discussion_keeps_its_prompt_and_a_new_resume_child_carries_the_answer(self) -> None:
        ticket = planned_ticket()
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        discussion = schedule_card_discussion(parked, event_id="one", message="Show me the rule")
        discussion.status = Task.Status.CLAIMED
        discussion.save(update_fields=["status"])
        prompt = discussion.execution_reason

        resumed = schedule_resume(parked, answer="Approve", question="Change the rule?")

        assert resumed.pk != discussion.pk
        assert resumed.parent_task == parked
        assert resumed.status == Task.Status.PENDING
        assert resumed.execution_reason.startswith(f"{RESUME_ANSWER_PREFIX} Approve.")
        assert Task.objects.get(pk=discussion.pk).execution_reason == prompt
        assert schedule_resume(parked, answer="Approve", question="Change the rule?").pk == resumed.pk
        assert parked.child_tasks.count() == 2

    def test_owner_answer_behind_a_running_discussion_resumes_the_task(self) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        card = DeferredQuestion.record("Should we adopt the new dependency?", card=OWNER_CARD, parked_task=task)
        discussion = schedule_card_discussion(task, event_id="one", message="Show me the rule")
        Task.objects.filter(pk=discussion.pk).update(status=Task.Status.CLAIMED)

        answer_on_slack(card, "Yes")

        resume = task.child_tasks.exclude(pk=discussion.pk).get()
        assert resume.execution_reason.startswith(f"{RESUME_ANSWER_PREFIX} Yes.")
        assert RESUME_ANSWER_PREFIX not in Task.objects.get(pk=discussion.pk).execution_reason

    def test_multiple_messages_and_later_answer_reach_one_pending_child(self) -> None:
        ticket = planned_ticket()
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

        first = schedule_card_discussion(parked, event_id="one", message="Show me the rule")
        duplicate = schedule_card_discussion(parked, event_id="one", message="Show me the rule")
        second = schedule_card_discussion(parked, event_id="two", message="Explain the exception")
        answered = schedule_resume(parked, answer="Approve", question="Change the rule?")

        assert first.pk == duplicate.pk == second.pk == answered.pk
        assert parked.child_tasks.count() == 1
        assert "Show me the rule" in answered.execution_reason
        assert "Explain the exception" in answered.execution_reason
        assert "Approve" in answered.execution_reason
        assert schedule_resume(parked, answer="Approve", question="Change the rule?").pk == answered.pk


class TestAnOwnerActionCardResumesNothing(TestCase):
    def test_only_a_card_without_an_action_resumes_its_task(self) -> None:
        action = ActionRequest(kind=OwnerActionKind.VOID, target="1", binding="digest")
        for card, marker, resumes in (
            (OWNER_CARD, "", True),
            (dataclasses.replace(OWNER_CARD, action=action), action_marker(action), False),
        ):
            with self.subTest(resumes=resumes):
                ticket = planned_ticket()
                task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
                row = DeferredQuestion.record("Should I go ahead?", parked_task=task, dedupe_marker=marker, card=card)
                answered = row.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
                assert answered is not None

                assert (resume_on_answer(answered, task) is not None) == resumes

    def test_an_answer_kept_for_a_conversation_build_task_mints_no_resume(self) -> None:
        ticket = Ticket.objects.create(issue_url=slack_conversation_anchor(channel="D1", slack_ts="1.0"))
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        row = DeferredQuestion.record("Which approach?", parked_task=task, card=OWNER_CARD)
        answered = row.apply_answer("Use the smaller fix", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        assert answered is not None
        assert resume_on_answer(answered, task) is None
        assert not task.child_tasks.exists()


class TestAnOverCapParentResumesFresh(TestCase):
    """A needs-input parent whose conversation outgrew the resume cap answers FRESH, carrying the exchange."""

    QUESTION = "Which vault entry should the deploy use?"
    ANSWER = "use the vault entry"

    def _answered(self, context_tokens: int) -> tuple[Task, Task]:
        ticket = planned_ticket(short_description="The widget rollout")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        TaskAttempt.objects.create(
            task=task,
            result=owner_stop(self.QUESTION, "credentials"),
            context_tokens=context_tokens,
            context_window_tokens=1_000_000,
        )
        ticket.merge_extra(merge_into_dicts={"pydantic_ai_threads": {str(task.pk): "stored-thread"}})
        task.complete()
        answered = DeferredQuestion.objects.get(parked_task=task).apply_answer(
            self.ANSWER, resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )
        child = resume_on_answer(answered, task) if answered is not None else None
        assert child is not None
        return task, child

    def test_a_parent_that_filled_its_window_yields_a_fresh_child_carrying_the_question_and_the_answer(self) -> None:
        task, child = self._answered(1_000_000)

        assert child.session_continuation == Task.SessionContinuation.FRESH
        prompt = dispatch_reason(child)
        assert self.ANSWER in prompt
        assert self.QUESTION in prompt
        assert RESUME_CONTINUATION_CLAUSE not in prompt
        assert schedule_resume(task, answer=self.ANSWER, question=self.QUESTION).pk == child.pk

    def test_a_parent_that_filled_its_window_loses_its_stored_thread(self) -> None:
        task, _ = self._answered(1_000_000)

        assert not task.ticket.has_task_thread(int(task.pk))

    def test_a_parent_with_room_in_its_window_still_resumes_its_own_conversation(self) -> None:
        task, child = self._answered(999_999)

        assert child.session_continuation == Task.SessionContinuation.PARENT
        assert child.execution_reason == f"{RESUME_ANSWER_PREFIX} {self.ANSWER}."
        assert RESUME_CONTINUATION_CLAUSE in dispatch_reason(child)
        assert task.ticket.has_task_thread(int(task.pk))
