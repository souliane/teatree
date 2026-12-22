"""``t3 <overlay> questions apply-recorded`` — a human-driven session applies a rule the owner recorded.

The command may carry out ONE decision: the owner's standing rule that a manual override whose stated
condition has cleared is lifted. Everything else stays their tap in Slack, so the load-bearing assertions
are the refusals — each leaves the card pending and writes nothing.
"""

import dataclasses
import datetime as dt
import io
import json
from collections.abc import Collection, Mapping

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.recorded_rule import RecordedRuleRefusedError, apply_recorded_rule
from teatree.core.asking.standing_question import ask_always_or_once
from teatree.core.factory.parked_ticket_decision import (
    RETIRE_ANSWER,
    TRY_AGAIN_ANSWER,
    apply_retire_answers,
    ask_owner_about_parked,
)
from teatree.core.factory.parked_tickets import aged_parked_tasks
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import ADMIN_KEPT_DECISIONS, AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import Directive, Loop, Prompt, PullRequest, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.mechanism_sketch import sketch_from_envelope
from teatree.core.models.pending_pull_request import PendingPullRequest
from teatree.core.models.question_actions import RECORDED_RULE_ACTION
from teatree.core.worktree.stuck_pr_notice import KEEP_TRYING, MARKER_PREFIX, STOP_REMINDING, discharge_stopped
from teatree.loop.scanners.override_lift import OVERRIDE_LIFT_RULE, raise_override_lift_questions
from tests._expedite_kit import expedite_rows
from tests._harness_env import human_cli_session
from tests._owner_channel import ARCHITECTURE_CARD
from tests.teatree_core.models.test_mechanism_sketch import valid_envelope

_PR_URL = "https://example.test/org/repo/-/merge_requests/7"
_NOW = dt.datetime(2026, 8, 28, 12, 0, tzinfo=dt.UTC)
_RULE_KEY = "override-lift:reason-cleared"


def _standing_override(reason: str, *, name: str = "waiting", age: dt.timedelta = dt.timedelta(0)) -> None:
    prompt, _ = Prompt.objects.get_or_create(name="override-lift", defaults={"body": "x"})
    Loop.objects.create(name=name, delay_seconds=60, prompt=prompt)
    Loop.objects.set_manual_override(name, runs=False, reason=reason)
    Loop.objects.filter(name=name).update(override_set_at=_NOW - age)


def _settled_pr(url: str = _PR_URL) -> None:
    ticket = Ticket.objects.create(overlay="t", issue_url=f"{url}/issue")
    PullRequest.objects.create(ticket=ticket, url=url, repo="r", iid="7", state=PullRequest.State.MERGED)


def _cleared_override_card() -> DeferredQuestion:
    _settled_pr()
    _standing_override(f"pr:{_PR_URL}")
    raise_override_lift_questions(_NOW)
    return DeferredQuestion.objects.get()


def _rewrite(question: DeferredQuestion, **evidence: object) -> DeferredQuestion:
    question.evidence = {**question.evidence, **evidence}
    question.save(update_fields=["evidence"])
    return question


class _ApplyRecordedCase(TestCase):
    def setUp(self) -> None:
        Loop.objects.all().delete()

    def apply(self, question: DeferredQuestion, answer: str) -> None:
        with human_cli_session():
            call_command("questions", "apply-recorded", question.pk, answer, stdout=io.StringIO())

    def refuse(
        self,
        question: DeferredQuestion,
        answer: str,
        cause: str,
        *,
        extra: Mapping[str, str] | None = None,
        drop: Collection[str] = (),
    ) -> None:
        err = io.StringIO()
        with human_cli_session(extra, drop=drop), pytest.raises(SystemExit) as raised:
            call_command("questions", "apply-recorded", question.pk, answer, stdout=io.StringIO(), stderr=err)
        assert raised.value.code == 2
        assert cause in err.getvalue()
        question.refresh_from_db()
        assert question.is_pending
        assert not question.audits.exists()


class TestARecordedRuleIsApplied(_ApplyRecordedCase):
    def test_lift_it_resolves_the_card_as_the_agent_and_cites_the_rule(self) -> None:
        question = _cleared_override_card()

        self.apply(question, "Lift it")

        question.refresh_from_db()
        assert (question.answer_text, question.resolved_via) == ("Lift it", DeferredQuestion.ResolvedVia.AGENT)
        assert not question.answered_on_owner_channel
        audit = question.audits.get()
        assert (audit.action, audit.answer_text) == (RECORDED_RULE_ACTION, "Lift it")
        assert _RULE_KEY in audit.note
        assert "sess-abc" in audit.note

    def test_an_in_session_apply_is_audited_as_the_session_with_no_resolver_identity(self) -> None:
        question = _cleared_override_card()

        self.apply(question, "Lift it")

        audit = question.audits.get()
        assert audit.note == f"Recorded rule {_RULE_KEY}, applied in session sess-abc"
        assert audit.resolver_id == ""

    def test_the_answer_is_matched_whatever_its_case_and_stored_as_recorded(self) -> None:
        question = _cleared_override_card()

        self.apply(question, " lift IT ")

        question.refresh_from_db()
        assert question.answer_text == "Lift it"

    def test_a_card_already_settled_is_refused_without_a_second_audit_row(self) -> None:
        question = _cleared_override_card()
        self.apply(question, "Lift it")
        err = io.StringIO()

        with human_cli_session(), pytest.raises(SystemExit) as raised:
            call_command("questions", "apply-recorded", question.pk, "Lift it", stdout=io.StringIO(), stderr=err)

        assert raised.value.code == 2
        assert "already settled" in err.getvalue()
        assert question.audits.count() == 1

    def test_an_owner_tap_that_lands_while_the_rule_is_checked_wins(self) -> None:
        question = _cleared_override_card()

        def the_owner_taps_meanwhile(marker: str) -> bool:
            question.apply_answer("Keep it", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
            return True

        racing_rule = dataclasses.replace(OVERRIDE_LIFT_RULE, still_holds=the_owner_taps_meanwhile)

        with pytest.raises(RecordedRuleRefusedError, match="settled by someone else first"):
            apply_recorded_rule(question.pk, "Lift it", rules=(racing_rule,), session_id="sess-abc", resolver_id="")

        question.refresh_from_db()
        assert (question.answer_text, question.resolved_via) == ("Keep it", DeferredQuestion.ResolvedVia.SLACK)
        assert not question.audits.filter(action=RECORDED_RULE_ACTION).exists()


class TestTheSessionIsVerified(_ApplyRecordedCase):
    def test_a_session_that_is_not_a_human_driven_cli_with_an_id_is_refused(self) -> None:
        question = _cleared_override_card()
        sdk = {"CLAUDE_CODE_ENTRYPOINT": "sdk-py", "CLAUDE_AGENT_SDK_VERSION": "0.2.161"}
        runner = {"T3_LOOP_RUNNER_SESSION": "loop-runner", "T3_LOOP_RUNNER_PID": "7"}
        cases = [
            ("dispatched agent", "dispatched agent", {"T3_DISPATCHED_AGENT": "1"}, ()),
            ("loop runner", "loop runner", runner, ()),
            ("outside Claude", "not a human-driven CLI session", {}, ("CLAUDECODE",)),
            ("SDK worker", "not a human-driven CLI session", sdk, ()),
            ("session id never forwarded", "no session id", {}, ("CLAUDE_CODE_SESSION_ID",)),
        ]
        for name, cause, extra, drop in cases:
            with self.subTest(name):
                self.refuse(question, "Lift it", cause, extra=extra, drop=drop)


class TestOnlyTheRecordedRuleIsApplied(_ApplyRecordedCase):
    def test_a_card_on_one_of_the_owners_kept_limits_is_refused(self) -> None:
        question = _cleared_override_card()
        for decision in (*ADMIN_KEPT_DECISIONS, AdminDecision.PRODUCT_SCOPE):
            with self.subTest(decision):
                self.refuse(_rewrite(question, decision=decision.value), "Lift it", f"{decision.value} card")

    def test_a_row_without_a_decision_is_refused(self) -> None:
        question = _cleared_override_card()
        question.evidence = {key: value for key, value in question.evidence.items() if key != "decision"}
        question.save(update_fields=["evidence"])

        self.refuse(question, "Lift it", "not an owner card")

    def test_an_action_card_is_refused_whatever_else_matches(self) -> None:
        action = {"kind": "void", "target": "ticket-1", "binding": "abc123"}

        self.refuse(_rewrite(_cleared_override_card(), action=action), "Lift it", "action card")

    def test_options_the_rule_did_not_record_are_refused(self) -> None:
        question = _cleared_override_card()
        _standing_override("waiting on the vendor", name="vendor", age=dt.timedelta(days=30))
        raise_override_lift_questions(_NOW)
        prose_branch = DeferredQuestion.objects.exclude(pk=question.pk).get()
        lift, keep = json.loads(question.options_json)
        variants = {
            "an agent-authored extra option": [lift, keep, {"label": "Delete the loop", "description": "Gone."}],
            "a reworded description": [{**lift, "description": "Run everything."}, keep],
            "a card with no option": [],
            "the options the producer gives a prose-reasoned override": json.loads(prose_branch.options_json),
        }
        for name, options in variants.items():
            with self.subTest(name):
                question.options_json = json.dumps(options)
                question.save(update_fields=["options_json"])
                self.refuse(question, "Lift it", "options differ")

    def test_an_answer_the_rule_does_not_record_is_refused(self) -> None:
        question = _cleared_override_card()

        for answer in ("Keep it", "Lift it and delete the loop", ""):
            with self.subTest(answer):
                self.refuse(question, answer, "records 'Lift it'")

    def test_a_card_from_a_producer_the_table_lacks_is_refused_and_a_directive_stays_pending(self) -> None:
        directive = Directive.objects.capture("max 1 MR per repo for overlay X", source=Directive.Source.CLI)
        directive.record_interpretation(sketch_from_envelope(valid_envelope()), constraint_statement="one open PR")
        cards = {
            "hand-made card": (
                DeferredQuestion.record("Should I go ahead?", card=ARCHITECTURE_CARD, dedupe_marker="hand-made:1"),
                "Yes",
            ),
            "directive always-or-once": (ask_always_or_once(directive), "Always, for new work"),
        }

        for name, (question, answer) in cards.items():
            with self.subTest(name):
                self.refuse(question, answer, "no recorded rule")

        directive.refresh_from_db()
        assert directive.state == Directive.State.INTERPRETED
        assert directive.ratify_question.is_pending

    def test_a_regressed_card_cannot_borrow_the_cleared_condition_of_another_override(self) -> None:
        question = _cleared_override_card()
        other_pr = "https://example.test/org/repo/-/merge_requests/8"
        _settled_pr(other_pr)
        _standing_override(f"pr:{other_pr}", name="other")
        PullRequest.objects.filter(url=_PR_URL).update(state=PullRequest.State.OPEN)

        self.refuse(question, "Lift it", "no longer holds")

    def test_a_prose_reasoned_override_never_clears_a_card_dressed_as_machine_checkable(self) -> None:
        _standing_override("waiting on the vendor", age=dt.timedelta(days=30))
        raise_override_lift_questions(_NOW)
        question = DeferredQuestion.objects.get()
        question.options_json = json.dumps([option.as_dict() for option in OVERRIDE_LIFT_RULE.options])
        question.save(update_fields=["options_json"])

        self.refuse(question, "Lift it", "no longer holds")


class TestOwnerKeptProducersStayWithTheOwner(_ApplyRecordedCase):
    def _stuck_pr_card(self, branch: str) -> tuple[PendingPullRequest, DeferredQuestion]:
        # raise_card hands the wording to a composing agent; these tests start from the card that agent records.
        row = PendingPullRequest.objects.create(repo_path="/w/clone", branch=branch, reason="first defer")
        card = QuestionCard(
            about=CardSubject.factory("The widget rollout plan"),
            decision=AdminDecision.IRREVERSIBLE,
            checked=("The pull request is still owed after 3 attempts.",),
            blocker="Only you can stop reminders while a pull request is still owed.",
            why="The last attempt could not open the pull request.",
            options=(
                CardOption(KEEP_TRYING, "I continue trying to open the pull request.", recommended=True),
                CardOption(STOP_REMINDING, "I retire this reminder and leave the branch untouched."),
            ),
            subject=f"pending-pr:{row.pk}",
        )
        question = DeferredQuestion.record(
            "Should I keep trying to open this pull request?",
            dedupe_marker=f"{MARKER_PREFIX}{row.pk}",
            card=card,
            composed=True,
        )
        return row, question

    def _parked_card(self) -> tuple[Ticket, DeferredQuestion]:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/1", state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(overlay="test", ticket=ticket)
        task = Task.objects.create(
            ticket=ticket, session=session, status=Task.Status.FAILED, execution_reason=HALT_STAMP
        )
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - dt.timedelta(days=15))
        question = ask_owner_about_parked(aged_parked_tasks())
        assert question is not None
        return ticket, question

    def test_a_stuck_pull_request_or_parked_ticket_card_is_refused_for_every_option(self) -> None:
        cards = {
            "stuck pull request": (self._stuck_pr_card("feat/stuck")[1], (KEEP_TRYING, STOP_REMINDING)),
            "parked tickets": (self._parked_card()[1], (RETIRE_ANSWER, TRY_AGAIN_ANSWER)),
        }

        for producer, (question, answers) in cards.items():
            for answer in answers:
                with self.subTest(producer=producer, answer=answer):
                    self.refuse(question, answer, "irreversible card")

    def test_an_agent_answer_stops_no_reminder_that_the_owners_tap_would_stop(self) -> None:
        agent_row, agent_card = self._stuck_pr_card("feat/agent")
        slack_row, slack_card = self._stuck_pr_card("feat/slack")
        _resolve(agent_card, STOP_REMINDING, DeferredQuestion.ResolvedVia.AGENT)
        _resolve(slack_card, STOP_REMINDING, DeferredQuestion.ResolvedVia.SLACK)

        discharge_stopped([agent_row, slack_row])

        assert PendingPullRequest.objects.filter(pk=agent_row.pk).exists()
        assert not PendingPullRequest.objects.filter(pk=slack_row.pk).exists()

    def test_an_agent_answer_retires_no_ticket_that_the_owners_tap_would_retire(self) -> None:
        ticket, question = self._parked_card()
        _resolve(question, RETIRE_ANSWER, DeferredQuestion.ResolvedVia.AGENT)

        assert apply_retire_answers(aged_parked_tasks()) == 0
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED

        DeferredQuestion.objects.filter(pk=question.pk).update(resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        assert apply_retire_answers(aged_parked_tasks()) == 1
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED

    def test_retiring_a_parked_ticket_clears_its_expedited_flag_in_the_database(self) -> None:
        ticket, question = self._parked_card()
        expedite_rows(Ticket.objects.filter(pk=ticket.pk))
        _resolve(question, RETIRE_ANSWER, DeferredQuestion.ResolvedVia.SLACK)

        assert apply_retire_answers(aged_parked_tasks()) == 1

        ticket.refresh_from_db()
        assert (ticket.state, ticket.due_now) == (Ticket.State.IGNORED, False)


def _resolve(question: DeferredQuestion, answer: str, via: str) -> None:
    resolved = question.apply_answer(answer, resolved_via=via)
    assert resolved is not None
    if via == DeferredQuestion.ResolvedVia.AGENT:
        resolved.audits.create(action=RECORDED_RULE_ACTION, answer_text=answer, note=f"Recorded rule {_RULE_KEY}")
