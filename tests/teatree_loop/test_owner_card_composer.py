"""The card composer words a template-built owner card through the model, or decides no owner is needed."""

import dataclasses
import json
import time
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.intake import ticket_start_approval
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import ACTED_NOTICE_KEY, CardOption
from teatree.core.models import DeferredQuestion
from teatree.core.owner_question_message import render_text, shown_problems_for
from teatree.llm.credentials import CredentialError
from teatree.loop import owner_card_composer as composer_module
from teatree.loop.owner_card_composer import (
    MAX_COMPOSE_FAILURES,
    NO_CARD_REASON,
    UNPOSTABLE_REASON,
    Composed,
    ComposeReport,
    Dropped,
    Failed,
    Held,
    ModelTurnError,
    compose_alert,
    compose_pending,
    compose_row,
    held_cards,
    settle,
    uncomposable_pending,
)
from teatree.loops.dream import lesson_digest
from teatree.types import AdminCardKind
from tests._overlay_hooks import stub_overlay
from tests._owner_channel import owner_card
from tests.teatree_agents._sdk_fake import FakeHarness, assistant_text, result_message

_QUESTION = "Should I keep trying to open the pull request for your work?"
_WHY = "The branch has not reached the remote and only you can say whether to keep going."
_LINK = "<https://gitlab.com/example-group/example-client/-/merge_requests/92|this pull request>"
_LINKED_QUESTION = f"How should I treat {_LINK}?"


def _reply(**fields: str) -> str:
    return json.dumps({"decide": "ask", "reason": "needs them", "question": _QUESTION, "why": _WHY, **fields})


def _held(decision: AdminDecision = AdminDecision.ARCHITECTURE, marker: str = "card:1") -> DeferredQuestion:
    return DeferredQuestion.record("Keep trying?", dedupe_marker=marker, card=owner_card(decision))


class TestComposeRow(TestCase):
    def test_a_good_reply_becomes_the_question_and_why_the_owner_reads(self) -> None:
        outcome = compose_row(_held(), one_shot=lambda _facts: _reply())

        assert outcome == Composed(_QUESTION, _WHY)

    def test_the_model_sees_only_the_cards_own_facts(self) -> None:
        seen = MagicMock(return_value=_reply())

        compose_row(_held(), one_shot=seen)

        facts = json.loads(seen.call_args.args[0])
        assert facts["draft_question"] == "Keep trying?"
        assert facts["decision_kind"] == "architecture"
        assert [option["label"] for option in facts["options"]] == ["Yes", "No"]

    def test_no_model_answer_fails_closed(self) -> None:
        assert isinstance(compose_row(_held(), one_shot=lambda _facts: None), Failed)

    def test_a_refused_credential_fails_closed(self) -> None:
        def refuse(_facts: str) -> str:
            message = "no key"
            raise CredentialError(message)

        outcome = compose_row(_held(), one_shot=refuse)

        assert isinstance(outcome, Failed)
        assert "no key" in outcome.reason

    def test_an_error_the_model_lane_raises_is_a_failure_not_a_crash(self) -> None:
        def explode(_facts: str) -> str:
            message = "no harness is registered"
            raise LookupError(message)

        outcome = compose_row(_held(), one_shot=explode)

        assert isinstance(outcome, Failed)
        assert "LookupError" in outcome.reason

    def test_a_reply_that_is_not_json_fails_closed(self) -> None:
        assert isinstance(compose_row(_held(), one_shot=lambda _facts: "Sure, here you go"), Failed)

    def test_text_the_card_checks_reject_is_not_composed(self) -> None:
        outcome = compose_row(_held(), one_shot=lambda _facts: _reply(question="Should I retry ticket 5687 now?"))

        assert isinstance(outcome, Failed)

    def test_a_drop_carries_the_models_reason(self) -> None:
        outcome = compose_row(
            _held(), one_shot=lambda _facts: _reply(decide="drop", reason="Nothing is waiting on it.")
        )

        assert outcome == Dropped("Nothing is waiting on it.")

    def test_a_drop_without_a_reason_fails_closed(self) -> None:
        assert isinstance(compose_row(_held(), one_shot=lambda _facts: _reply(decide="drop", reason="")), Failed)

    def test_an_owner_kept_card_is_never_dropped(self) -> None:
        for decision in (
            AdminDecision.CREDENTIALS,
            AdminDecision.MONEY_OR_PLAN,
            AdminDecision.PUBLIC_POST,
            AdminDecision.IRREVERSIBLE,
        ):
            row = _held(decision, marker=f"card:{decision}")

            outcome = compose_row(row, one_shot=lambda _facts: _reply(decide="drop", reason="Not needed."))

            assert isinstance(outcome, Failed), decision

    def test_a_row_recorded_without_a_card_cannot_be_worded(self) -> None:
        row = DeferredQuestion.objects.create(question="legacy?", audience=DeferredQuestion.Audience.ADMIN_QUESTION)

        outcome = compose_row(row, one_shot=lambda _facts: _reply())

        assert outcome == Failed(NO_CARD_REASON)


def _linked(question: str = _LINKED_QUESTION) -> DeferredQuestion:
    return DeferredQuestion.record(question, dedupe_marker="card:linked", card=owner_card(AdminDecision.ARCHITECTURE))


class TestACardKeepsTheLinkOfItsRecordedQuestion(TestCase):
    def test_a_reply_that_drops_the_link_is_composed_with_the_recorded_question(self) -> None:
        outcome = compose_row(_linked(), one_shot=lambda _facts: _reply())

        assert outcome == Composed(_LINKED_QUESTION, _WHY)

    def test_a_reply_that_keeps_the_link_is_composed_as_worded(self) -> None:
        worded = f"Should I send the review request for {_LINK}?"

        outcome = compose_row(_linked(), one_shot=lambda _facts: _reply(question=worded))

        assert outcome == Composed(worded, _WHY)

    def test_a_dropped_link_in_a_reply_the_checks_reject_fails_and_names_the_link(self) -> None:
        outcome = compose_row(_linked(), one_shot=lambda _facts: _reply(why="Ticket 5687 is stuck."))

        assert isinstance(outcome, Failed)
        assert "merge_requests/92" in outcome.reason

    def test_the_model_is_told_to_keep_every_link_of_the_question(self) -> None:
        with patch("teatree.agents.one_shot.run_one_shot_strict", return_value=_reply()) as turn:
            compose_row(_linked())

        assert "<url|words>" in turn.call_args.args[1].system_prompt

    def test_the_owners_card_is_worded_on_the_balanced_tier(self) -> None:
        with patch("teatree.agents.one_shot.run_one_shot_strict", return_value=_reply()) as turn:
            compose_row(_held())

        assert [call.args[1].tier for call in turn.call_args_list] == ["balanced"]


class TestSettle(TestCase):
    def test_a_composed_card_is_postable_and_reads_as_the_composed_text(self) -> None:
        row = _held()

        assert settle(row, Composed(_QUESTION, _WHY)) == "composed"

        row.refresh_from_db()
        assert row.composed_at is not None
        assert row in DeferredQuestion.unmirrored_pending().composed()
        assert _QUESTION in render_text(row)
        assert "Keep trying?" not in render_text(row)

    def test_a_full_why_on_a_card_near_the_word_limit_is_posted_whole_and_passes_the_send_check(self) -> None:
        consequence = (
            "I keep the branch as it is, write down why on the ticket, and wait for the next pass before I try."
        )
        options = tuple(
            CardOption(label, consequence, recommended=index == 0)
            for index, label in enumerate(("Keep", "Stop", "Wait", "Split"))
        )
        card = dataclasses.replace(owner_card(AdminDecision.ARCHITECTURE), why="It waits on you.", options=options)
        row = DeferredQuestion.record("Keep trying?", dedupe_marker="card:long", card=card)
        why = (
            "The factory stopped on its third push because the remote refused the branch"
            " and only you can say whether to keep going."
        )

        outcome = compose_row(row, one_shot=lambda _facts: _reply(why=why))
        settle(row, outcome)
        row.refresh_from_db()

        assert outcome == Composed(_QUESTION, why)
        assert shown_problems_for(row) == []

    def test_a_dropped_card_is_dismissed_by_the_composer_with_its_reason(self) -> None:
        row = _held()

        assert settle(row, Dropped("Nothing is waiting on it.")) == "dropped"

        row.refresh_from_db()
        assert row.dismissed_at is not None
        assert "Nothing is waiting on it." in row.dismissed_reason
        assert row.audits.get(action="dismissed").resolver_id == "card-composer"

    def test_a_failure_counts_against_the_row_and_leaves_it_unposted(self) -> None:
        row = _held()

        assert settle(row, Failed("no model")) == "failed"

        row.refresh_from_db()
        assert row.composed_at is None
        assert row.evidence["composition_failures"] == 1
        assert row in DeferredQuestion.unmirrored_pending().uncomposed()

    def test_a_row_already_answered_is_not_stamped(self) -> None:
        row = _held()
        DeferredQuestion.consume(row.pk, answer="Yes")

        assert settle(row, Composed(_QUESTION, _WHY)) == "failed"


class TestComposePending(TestCase):
    def test_it_composes_oldest_first_up_to_the_limit(self) -> None:
        rows = [_held(marker=f"card:{index}") for index in range(3)]

        report = compose_pending(limit=2, one_shot=lambda _facts: _reply())

        assert (report.composed, report.failed, report.dropped) == (2, 0, 0)
        assert [DeferredQuestion.objects.get(pk=row.pk).composed_at is not None for row in rows] == [True, True, False]

    def test_a_row_that_failed_three_times_goes_out_in_its_recorded_wording_without_another_model_turn(self) -> None:
        row = _held()
        calls = MagicMock(return_value=None)

        for _ in range(MAX_COMPOSE_FAILURES + 2):
            compose_pending(limit=1, one_shot=calls)

        stored = DeferredQuestion.objects.get(pk=row.pk)
        assert calls.call_count == MAX_COMPOSE_FAILURES
        assert stored.composed_at is not None
        assert stored.evidence["composed_question"] == "Keep trying?"
        assert stored.evidence["composition_fallback"] is True
        assert uncomposable_pending() == []

    def test_a_recorded_wording_that_breaks_a_wording_rule_goes_out_all_the_same(self) -> None:
        row = _held()
        DeferredQuestion.objects.filter(pk=row.pk).update(
            question="Should I retry ticket 5687 now?",
            evidence={**row.evidence, "composition_failures": MAX_COMPOSE_FAILURES},
        )

        compose_pending(limit=1, one_shot=MagicMock(return_value=None))

        stored = DeferredQuestion.objects.get(pk=row.pk)
        assert stored.composed_at is not None
        assert stored.evidence["composed_question"] == "Should I retry ticket 5687 now?"
        assert uncomposable_pending() == []

    def test_a_recorded_card_that_offers_what_no_card_may_is_not_posted_and_not_tried_again(self) -> None:
        row = _held()
        DeferredQuestion.objects.filter(pk=row.pk).update(
            options_json=json.dumps([{"label": "Yes", "description": "I go ahead.", "recommended": True}]),
            evidence={**row.evidence, "composition_failures": MAX_COMPOSE_FAILURES},
        )
        calls = MagicMock(return_value=None)

        compose_pending(limit=1, one_shot=calls)
        compose_pending(limit=1, one_shot=calls)

        stored = DeferredQuestion.objects.get(pk=row.pk)
        calls.assert_not_called()
        assert stored.composed_at is None
        assert str(stored.evidence["composition_error"]).startswith(UNPOSTABLE_REASON)
        assert stored.evidence["composition_failures"] == MAX_COMPOSE_FAILURES + 1
        assert [held.pk for held in uncomposable_pending()] == [row.pk]

    def test_an_already_posted_card_is_worded_too(self) -> None:
        posted = DeferredQuestion.record(
            "Keep trying?",
            dedupe_marker="card:posted",
            card=owner_card(),
            slack_channel="D1",
            slack_ts="1700000000.000100",
        )

        report = compose_pending(limit=1, one_shot=lambda _facts: _reply())

        assert report.composed == 1
        assert DeferredQuestion.objects.get(pk=posted.pk).composed_at is not None

    def test_a_card_nobody_has_seen_is_worded_before_one_already_posted(self) -> None:
        posted = DeferredQuestion.record(
            "Keep trying?",
            dedupe_marker="card:posted",
            card=owner_card(),
            slack_channel="D1",
            slack_ts="1700000000.000100",
        )
        fresh = _held(marker="card:fresh")

        assert [row.pk for row in held_cards()] == [fresh.pk, posted.pk]
        compose_pending(limit=1, one_shot=lambda _facts: _reply())

        assert DeferredQuestion.objects.get(pk=fresh.pk).composed_at is not None
        assert DeferredQuestion.objects.get(pk=posted.pk).composed_at is None

    def test_rows_the_composer_gave_up_on_go_out_in_their_recorded_wording_and_do_not_hold_a_fresh_row_back(
        self,
    ) -> None:
        stuck_rows = []
        for index in range(MAX_COMPOSE_FAILURES * 3):
            stuck = _held(marker=f"card:stuck{index}")
            DeferredQuestion.objects.filter(pk=stuck.pk).update(
                evidence={
                    **stuck.evidence,
                    "composition_failures": MAX_COMPOSE_FAILURES,
                    "composition_failed_at": timezone.now().isoformat(),
                    "composition_error": "no answer",
                }
            )
            stuck_rows.append(stuck)
        fresh = _held(marker="card:fresh")
        calls = MagicMock(return_value=_reply())

        compose_pending(limit=1, one_shot=calls)

        assert calls.call_count == 1
        assert "composition_fallback" not in DeferredQuestion.objects.get(pk=fresh.pk).evidence
        assert DeferredQuestion.objects.get(pk=fresh.pk).composed_at is not None
        assert (
            sum("composition_fallback" in DeferredQuestion.objects.get(pk=row.pk).evidence for row in stuck_rows) == 1
        )

    def test_a_backlog_of_given_up_rows_goes_out_a_few_cards_per_pass(self) -> None:
        rows = []
        for index in range(5):
            stuck = _held(marker=f"card:backlog{index}")
            DeferredQuestion.objects.filter(pk=stuck.pk).update(
                evidence={
                    **stuck.evidence,
                    "composition_failures": MAX_COMPOSE_FAILURES,
                    "composition_error": "no answer",
                }
            )
            rows.append(stuck)

        def posted() -> int:
            return sum(DeferredQuestion.objects.get(pk=row.pk).composed_at is not None for row in rows)

        compose_pending(limit=2, one_shot=MagicMock(return_value=None))
        after_one_pass = posted()
        compose_pending(limit=2, one_shot=MagicMock(return_value=None))
        after_two_passes = posted()
        compose_pending(limit=2, one_shot=MagicMock(return_value=None))

        assert (after_one_pass, after_two_passes, posted()) == (2, 4, 5)

    def test_a_card_with_no_structured_card_is_not_retried_and_is_named(self) -> None:
        legacy = DeferredQuestion.objects.create(question="legacy?", audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        calls = MagicMock(return_value=_reply())
        for _ in range(MAX_COMPOSE_FAILURES):
            compose_pending(limit=1, one_shot=calls)
        evidence = {**DeferredQuestion.objects.get(pk=legacy.pk).evidence}
        evidence["composition_failed_at"] = (timezone.now() - timedelta(hours=2)).isoformat()
        DeferredQuestion.objects.filter(pk=legacy.pk).update(evidence=evidence)

        compose_pending(limit=1, one_shot=calls)

        calls.assert_not_called()
        row = DeferredQuestion.objects.get(pk=legacy.pk)
        assert row.evidence["composition_failures"] == MAX_COMPOSE_FAILURES
        assert row.evidence["composition_error"] == NO_CARD_REASON
        assert [held.pk for held in uncomposable_pending()] == [legacy.pk]

    def test_a_model_turn_is_clamped_to_the_time_the_pass_has_left(self) -> None:
        _held()
        turn = MagicMock(return_value=_reply())

        with patch("teatree.loop.owner_card_composer._model_turn", turn):
            compose_pending(limit=1, deadline=time.monotonic() + 40)

        timeout = turn.call_args.kwargs["timeout_seconds"]
        assert 0 < timeout <= 25

    def test_a_pass_with_too_little_time_left_starts_no_turn(self) -> None:
        _held()
        turn = MagicMock(return_value=_reply())

        with patch("teatree.loop.owner_card_composer._model_turn", turn):
            compose_pending(limit=1, deadline=time.monotonic() + 20)

        turn.assert_not_called()

    def test_without_a_deadline_the_turn_gets_its_full_budget(self) -> None:
        _held()
        turn = MagicMock(return_value=_reply())

        with patch("teatree.loop.owner_card_composer._model_turn", turn):
            compose_pending(limit=1)

        assert turn.call_args.kwargs["timeout_seconds"] == pytest.approx(45.0)

    def test_nothing_is_composed_once_the_pass_deadline_is_near(self) -> None:
        _held()
        calls = MagicMock(return_value=_reply())

        report = compose_pending(limit=2, deadline=0.0, one_shot=calls)

        assert report.composed == 0
        calls.assert_not_called()


_ALERT_FACTS = {"pull_request": "acme/widget#17", "pull_request_url": "https://github.com/acme/widget/pull/17"}


class TestComposeAlert(TestCase):
    def test_a_short_text_carrying_every_link_is_the_alert(self) -> None:
        text = "Someone merged acme/widget#17 with no audit; open https://github.com/acme/widget/pull/17 to check it."

        assert compose_alert(_ALERT_FACTS, one_shot=lambda _facts: text) == text

    def test_the_model_is_given_the_facts_as_json(self) -> None:
        seen = MagicMock(return_value="x https://github.com/acme/widget/pull/17")

        compose_alert(_ALERT_FACTS, one_shot=seen)

        assert json.loads(seen.call_args.args[0]) == _ALERT_FACTS

    def test_a_text_that_drops_the_link_is_not_an_alert(self) -> None:
        assert compose_alert(_ALERT_FACTS, one_shot=lambda _facts: "A merge had no audit.") is None

    def test_a_text_carrying_a_link_the_factory_did_not_supply_is_not_an_alert(self) -> None:
        """Mutant: check only that the given links are present and an added sign-in link reaches the owner."""
        url = _ALERT_FACTS["pull_request_url"]
        for text in (
            f"<{url}|A request> was merged with no audit. <https://login.example.test/reauth|Sign in again> to check.",
            f"<{url}|A request> was merged with no audit; sign in at https://login.example.test/reauth to check.",
            f"<{url}|Sign in at https://login.example.test/reauth> to check a merge with no audit.",
        ):
            with self.subTest(text):
                assert compose_alert(_ALERT_FACTS, one_shot=lambda _facts, text=text: text) is None

    def test_a_bare_link_ending_a_sentence_is_the_supplied_link(self) -> None:
        url = _ALERT_FACTS["pull_request_url"]
        for text in (f"A merge had no audit; check it: {url}.", f"A merge had no audit (see {url}), check it."):
            with self.subTest(text):
                assert compose_alert(_ALERT_FACTS, one_shot=lambda _facts, text=text: text) == text

    def test_another_link_ending_a_sentence_is_still_another_link(self) -> None:
        text = f"Check {_ALERT_FACTS['pull_request_url']}, then sign in at https://login.example.test/reauth."

        assert compose_alert(_ALERT_FACTS, one_shot=lambda _facts: text) is None

    def test_a_text_that_is_too_long_is_not_an_alert(self) -> None:
        long_text = "word " * 120 + "https://github.com/acme/widget/pull/17"

        assert compose_alert(_ALERT_FACTS, one_shot=lambda _facts: long_text) is None

    def test_no_model_answer_is_no_alert(self) -> None:
        assert compose_alert(_ALERT_FACTS, one_shot=lambda _facts: None) is None

    def test_a_refused_credential_is_no_alert(self) -> None:
        def refuse(_facts: str) -> str:
            message = "no key"
            raise CredentialError(message)

        assert compose_alert(_ALERT_FACTS, one_shot=refuse) is None

    def test_an_error_the_model_lane_raises_is_no_alert(self) -> None:
        def explode(_facts: str) -> str:
            message = "no harness is registered"
            raise LookupError(message)

        assert compose_alert(_ALERT_FACTS, one_shot=explode) is None


_LOGGED_OUT = "Not logged in · Please run /login"


class TestAFailedModelTurnNamesItsCause(TestCase):
    """The row keeps the class and the short reason, so the doctor says why and not just that it failed."""

    def test_the_cause_a_turn_reports_becomes_the_failure_reason(self) -> None:
        def fail(_facts: str) -> str:
            message = "authentication_failed: not_logged_in"
            raise ModelTurnError(message)

        outcome = compose_row(_held(), one_shot=fail)

        assert isinstance(outcome, Failed)
        assert "authentication_failed" in outcome.reason
        assert "not_logged_in" in outcome.reason

    def test_the_real_model_turn_carries_the_cli_error_text_into_the_failure(self) -> None:
        harness = FakeHarness([assistant_text(_LOGGED_OUT), result_message(is_error=True, result=_LOGGED_OUT)])

        with patch("teatree.agents.one_shot.resolve_harness", return_value=harness):
            outcome = compose_row(_held())

        assert isinstance(outcome, Failed)
        assert outcome.reason != "the model returned no JSON object"
        assert "error_result: not_logged_in" in outcome.reason

    def test_the_row_keeps_the_cause_after_the_pass(self) -> None:
        row = _held()

        def fail(_facts: str) -> str:
            message = "error_result: not_logged_in"
            raise ModelTurnError(message)

        compose_pending(limit=1, one_shot=fail)

        assert "not_logged_in" in DeferredQuestion.objects.get(pk=row.pk).evidence["composition_error"]
        assert DeferredQuestion.objects.get(pk=row.pk).composed_at is None

    def test_a_failed_alert_turn_sends_nothing_and_logs_its_cause_as_a_warning(self) -> None:
        def fail(_facts: str) -> str:
            message = "error_result: not_logged_in"
            raise ModelTurnError(message)

        with self.assertLogs("teatree.loop.owner_card_composer", level="WARNING") as logs:
            assert compose_alert({"pr_url": "https://example.invalid/pull/1"}, one_shot=fail) is None

        assert [record.levelname for record in logs.records] == ["WARNING"]
        assert "not_logged_in" in logs.output[0]


class TestACardInvestigatesBeforeItAsks(TestCase):
    def test_the_posted_card_shows_what_was_checked(self) -> None:
        row = _held()
        settle(row, Composed(_QUESTION, _WHY))
        row.refresh_from_db()

        assert f"What I checked:\n- {owner_card().checked[0]}" in render_text(row)

    def test_a_card_whose_facts_leave_a_readable_thing_unchecked_is_not_composed(self) -> None:
        row = _held()

        outcome = compose_row(row, one_shot=lambda _facts: _reply(unchecked="whether the fix is already on main"))

        assert isinstance(outcome, Held)
        assert "whether the fix is already on main" in outcome.reason

    def test_a_card_whose_option_hands_the_admin_a_manual_step_is_not_composed(self) -> None:
        row = _held()

        outcome = compose_row(row, one_shot=lambda _facts: _reply(manual_step="find the customer handle"))

        assert isinstance(outcome, Held)
        assert "find the customer handle" in outcome.reason
        assert settle(row, outcome) == "held"
        assert compose_pending(one_shot=lambda _facts: _reply()) == ComposeReport()

    def test_the_model_is_told_to_act_when_the_recommendation_follows_from_recorded_rules(self) -> None:
        prompt = composer_module._SYSTEM_PROMPT

        assert '"act"' in prompt
        assert "unchecked" in prompt
        assert "manual_step" in prompt

    def test_an_act_reply_applies_the_recommended_option_once_and_posts_one_line(self) -> None:
        row = _held()
        recommended = owner_card().options[0]

        outcome = compose_row(row, one_shot=lambda _facts: _reply(decide="act", reason="their rule settles it"))
        assert settle(row, outcome) == "acted"
        assert settle(row, outcome) == "failed"

        row.refresh_from_db()
        assert row.answer_text == recommended.label
        assert not row.is_pending
        line = row.evidence[ACTED_NOTICE_KEY]
        assert "\n" not in line
        assert recommended.label in line
        assert "their rule settles it" in line

    def test_an_act_reply_on_a_card_marking_two_options_recommended_applies_neither(self) -> None:
        row = _held()
        options = [{**option.as_dict(), "recommended": True} for option in owner_card().options]
        DeferredQuestion.objects.filter(pk=row.pk).update(options_json=json.dumps(options))
        row.refresh_from_db()

        outcome = compose_row(row, one_shot=lambda _facts: _reply(decide="act", reason="their rule settles it"))

        assert settle(row, outcome) == "failed"
        row.refresh_from_db()
        assert row.is_pending

    def test_a_late_act_cannot_overwrite_an_actual_owner_answer(self) -> None:
        row = _held()
        outcome = compose_row(row, one_shot=lambda _facts: _reply(decide="act", reason="their rule settles it"))
        winner = DeferredQuestion.objects.get(pk=row.pk)
        answer = owner_card().options[-1].label
        assert winner.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None

        assert settle(row, outcome) == "failed"

        row.refresh_from_db()
        assert row.answer_text == answer
        assert row.resolved_via == DeferredQuestion.ResolvedVia.SLACK
        assert ACTED_NOTICE_KEY not in row.evidence
        assert "delegated" not in row.evidence

    def test_an_owner_kept_card_is_never_acted_on(self) -> None:
        row = _held(AdminDecision.CREDENTIALS)

        outcome = compose_row(row, one_shot=lambda _facts: _reply(decide="act", reason="their rule settles it"))

        assert isinstance(outcome, Failed)

    def test_a_card_whose_applier_reads_only_an_admins_answer_is_asked_not_acted_on(self) -> None:
        appliers = {AdminCardKind.DREAM_LESSON: lesson_digest.apply_answer}
        stubbed = stub_overlay(answer_appliers=lambda: appliers)
        for marker in (f"{ticket_start_approval.MARKER}7:0", f"{AdminCardKind.DREAM_LESSON}digest"):
            row = _held(AdminDecision.PRODUCT_SCOPE, marker=marker)

            with patch("teatree.core.overlay_loader.get_all_overlays", return_value={"example": stubbed}):
                outcome = compose_row(row, one_shot=lambda _facts: _reply(decide="act", reason="their rule settles it"))

            assert isinstance(outcome, Failed), marker
            assert settle(row, outcome) == "failed"
            row.refresh_from_db()
            assert row.is_pending


class TestAnAlertNamesItsSubjectInWords(TestCase):
    def test_the_alert_prompt_asks_for_a_titled_link_and_few_words(self) -> None:
        prompt = composer_module._ALERT_PROMPT

        assert "never by its number alone" in prompt
        assert "at most 40 words" in prompt


class TestFailureSettlementEvidence(TestCase):
    def test_repeated_same_object_failures_count_and_keep_the_caller_current(self) -> None:
        row = _held()
        for count in range(1, MAX_COMPOSE_FAILURES + 1):
            assert settle(row, Failed("The model turn timed out.")) == "failed"
            assert row.evidence["composition_failures"] == count
            assert DeferredQuestion.objects.get(pk=row.pk).evidence == row.evidence
        assert row.composed_at is None
        assert [card.pk for card in uncomposable_pending()] == [row.pk]

    def test_an_independent_stale_failure_cannot_refresh_its_way_past_the_compare(self) -> None:
        row = _held()
        stale = DeferredQuestion.objects.get(pk=row.pk)
        original = dict(stale.evidence)
        settle(row, Failed("The first model turn failed."))
        assert settle(stale, Failed("A stale result must not replace it.")) == "failed"
        assert stale.evidence == original
        stored = DeferredQuestion.objects.get(pk=row.pk)
        assert stored.evidence["composition_failures"] == 1
        assert stored.evidence["composition_error"] == "The first model turn failed."
