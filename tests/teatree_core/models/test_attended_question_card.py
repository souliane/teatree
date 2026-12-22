"""An attended AskUserQuestion is linked to a durable row, and an answer to either settles both."""

import contextlib
import io
import json
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

import hooks.scripts.attended_question_card as attended_card
import hooks.scripts.hook_router as router
from hooks.scripts import owner_question_gate, question_mirror
from teatree.core.models.deferred_question import DeferredQuestion

QUESTION = "Ship it?"
HOOKS_JSON = Path(__file__).resolve().parents[3] / "hooks" / "factory-hooks.json"


def _ask(question: str = QUESTION, tool_use_id: str = "tu-1") -> dict:
    return {
        "tool_name": "AskUserQuestion",
        "session_id": "sess-attended",
        "run_id": "run-attended",
        "tool_use_id": tool_use_id,
        "tool_input": {"questions": [{"question": question, "options": [{"label": "Yes"}, {"label": "No"}]}]},
    }


def _answered(tool_response: object, tool_use_id: str = "tu-1") -> dict:
    return {
        "tool_name": "AskUserQuestion",
        "session_id": "sess-attended",
        "run_id": "run-attended",
        "tool_use_id": tool_use_id,
        "tool_response": tool_response,
    }


def _owner_card(question: str = QUESTION, **fields: object) -> DeferredQuestion:
    proven = {"session_id": "sess-attended", "run_id": "run-attended", **fields}
    return DeferredQuestion.objects.create(
        question=question, audience=DeferredQuestion.Audience.ADMIN_QUESTION, **proven
    )


class TestAnAttendedQuestionGetsADurableRow(TestCase):
    def setUp(self) -> None:
        live_turn = patch.object(owner_question_gate, "_is_live_user_turn", lambda _data: True)
        live_turn.start()
        self.addCleanup(live_turn.stop)

    def test_with_no_card_the_call_gets_an_internal_row_no_drain_reposts(self) -> None:
        assert question_mirror.handle_mirror_question_to_slack(_ask()) is False

        row = DeferredQuestion.objects.get()
        assert (row.question, row.tool_use_id, row.audience) == (QUESTION, "tu-1", DeferredQuestion.Audience.INTERNAL)
        assert not DeferredQuestion.unmirrored_pending().exists()
        assert DeferredQuestion.live_for_reply(channel="D0OWNER", after_ts="1779990002.000001") is None

    def test_a_prelinked_owner_card_is_reused_only_by_its_exact_call_identity(self) -> None:
        card = _owner_card(tool_use_id="tu-1", slack_ts="1779990001.000001", slack_channel="D0OWNER")

        question_mirror.handle_mirror_question_to_slack(_ask())

        card.refresh_from_db()
        assert card.tool_use_id == "tu-1"
        assert DeferredQuestion.objects.count() == 1

    def test_a_card_with_other_words_is_left_alone(self) -> None:
        card = _owner_card("Merge it?")

        question_mirror.handle_mirror_question_to_slack(_ask())

        card.refresh_from_db()
        assert card.tool_use_id == ""
        assert DeferredQuestion.objects.filter(tool_use_id="tu-1").exclude(pk=card.pk).count() == 1

    def test_a_harness_retry_of_the_same_call_keeps_one_row(self) -> None:
        question_mirror.handle_mirror_question_to_slack(_ask())
        question_mirror.handle_mirror_question_to_slack(_ask())

        assert DeferredQuestion.objects.count() == 1

    def test_a_call_with_no_id_cannot_be_linked_and_records_nothing(self) -> None:
        question_mirror.handle_mirror_question_to_slack(_ask(tool_use_id=""))

        assert DeferredQuestion.objects.count() == 0


class TestTheInClientAnswerSettlesTheLinkedRow(TestCase):
    def setUp(self) -> None:
        live_turn = patch.object(owner_question_gate, "_is_live_user_turn", lambda _data: True)
        live_turn.start()
        self.addCleanup(live_turn.stop)

    def test_the_in_client_choice_answers_the_row_as_a_local_answer(self) -> None:
        question_mirror.handle_mirror_question_to_slack(_ask())

        attended_card.handle_settle_attended_question(_answered({"answer": "Yes"}))

        row = DeferredQuestion.objects.get()
        assert (row.answer_text, row.resolved_via) == ("Yes", DeferredQuestion.ResolvedVia.LOCAL)
        assert row.answered_at is not None

    def test_a_card_answered_in_slack_first_keeps_that_answer(self) -> None:
        card = _owner_card(tool_use_id="tu-1", slack_ts="1779990001.000001", slack_channel="D0OWNER")
        question_mirror.handle_mirror_question_to_slack(_ask())
        card.refresh_from_db()
        card.apply_answer("No", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        attended_card.handle_settle_attended_question(_answered({"answer": "Yes"}))

        card.refresh_from_db()
        assert (card.answer_text, card.resolved_via) == ("No", DeferredQuestion.ResolvedVia.SLACK)

    def test_the_answers_mapping_of_a_multi_question_call_is_joined(self) -> None:
        question_mirror.handle_mirror_question_to_slack(_ask())

        attended_card.handle_settle_attended_question(_answered({"answers": {QUESTION: "Yes", "Other?": "No"}}))

        assert DeferredQuestion.objects.get().answer_text == "Yes; No"

    def test_an_unfamiliar_response_still_settles_the_row(self) -> None:
        question_mirror.handle_mirror_question_to_slack(_ask())

        attended_card.handle_settle_attended_question(_answered(["unexpected"]))

        assert DeferredQuestion.objects.get().answer_text == "answered in session"

    def test_another_call_or_another_tool_settles_nothing(self) -> None:
        question_mirror.handle_mirror_question_to_slack(_ask())

        attended_card.handle_settle_attended_question(_answered({"answer": "Yes"}, tool_use_id="tu-other"))
        attended_card.handle_settle_attended_question({**_answered({"answer": "Yes"}), "tool_name": "Bash"})

        assert DeferredQuestion.objects.get().answered_at is None


def _slack_answered_card(answer: str = "No", **fields: object) -> DeferredQuestion:
    card = _owner_card(slack_ts="1779990001.000001", slack_channel="D0OWNER", **{"tool_use_id": "tu-1", **fields})
    answered = card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    assert answered is not None
    return answered


class TestAQuestionTheOwnerAlreadyAnsweredInSlackIsNotAskedAgain(TestCase):
    def setUp(self) -> None:
        live_turn = patch.object(owner_question_gate, "_is_live_user_turn", lambda _data: True)
        live_turn.start()
        self.addCleanup(live_turn.stop)
        self.stdout = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.stdout))

    def test_the_call_is_denied_and_the_reason_carries_the_answer_the_owner_gave(self) -> None:
        _slack_answered_card("No", session_id="sess-attended")

        denied = question_mirror.handle_mirror_question_to_slack(_ask())

        assert denied is True
        assert "answered this question on Slack" in self.stdout.getvalue()
        assert "'No'" in self.stdout.getvalue()

    def test_a_card_of_another_session_or_one_answered_in_the_terminal_is_not_reused(self) -> None:
        _slack_answered_card("No", session_id="sess-other")
        local = _owner_card(session_id="sess-attended")
        assert local.apply_answer("No", resolved_via=DeferredQuestion.ResolvedVia.LOCAL) is not None

        assert question_mirror.handle_mirror_question_to_slack(_ask()) is False
        assert self.stdout.getvalue() == ""

    def test_the_answer_is_used_once_so_asking_again_after_the_denial_renders(self) -> None:
        _slack_answered_card("No", session_id="sess-attended")

        first = question_mirror.handle_mirror_question_to_slack(_ask())
        again = question_mirror.handle_mirror_question_to_slack(_ask(tool_use_id="tu-2"))

        assert (first, again) == (True, False)

    def test_a_harness_retry_of_the_denied_call_is_denied_again(self) -> None:
        _slack_answered_card("No", session_id="sess-attended")

        results = [question_mirror.handle_mirror_question_to_slack(_ask()) for _ in range(2)]

        assert results == [True, True]


class TestTheSessionIsToldWhenTheCardWasAnsweredInSlackFirst(TestCase):
    def setUp(self) -> None:
        live_turn = patch.object(owner_question_gate, "_is_live_user_turn", lambda _data: True)
        live_turn.start()
        self.addCleanup(live_turn.stop)
        self.stdout = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.stdout))

    def test_the_terminal_answer_arrives_with_the_slack_answer_named_in_the_context(self) -> None:
        card = _owner_card(tool_use_id="tu-1", slack_ts="1779990001.000001", slack_channel="D0OWNER")
        question_mirror.handle_mirror_question_to_slack(_ask())
        card.refresh_from_db()
        card.apply_answer("No", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        attended_card.handle_settle_attended_question(_answered({"answer": "Yes"}))

        context = json.loads(self.stdout.getvalue())["hookSpecificOutput"]
        assert context["hookEventName"] == "PostToolUse"
        assert "card in Slack" in context["additionalContext"]
        assert "'No'" in context["additionalContext"]
        assert "'Yes'" in context["additionalContext"]

    def test_a_terminal_answer_that_settles_the_row_says_nothing(self) -> None:
        question_mirror.handle_mirror_question_to_slack(_ask())

        attended_card.handle_settle_attended_question(_answered({"answer": "Yes"}))

        assert self.stdout.getvalue() == ""


class TestTheSettlingIsWiredIntoTheRouter(TestCase):
    def test_the_resolver_runs_after_every_tool_that_can_answer_a_question(self) -> None:
        assert attended_card.handle_settle_attended_question in router._HANDLERS["PostToolUse"]

    def test_a_question_reaches_the_post_tool_use_router_through_its_matcher(self) -> None:
        entries = json.loads(HOOKS_JSON.read_text())["hooks"]["PostToolUse"]
        matchers = [e["matcher"] for e in entries if any("hook_router.py" in h["command"] for h in e["hooks"])]

        assert any("AskUserQuestion" in matcher.split("|") for matcher in matchers)


class TestAttendedCardProvenance(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(owner_question_gate, "_is_live_user_turn", return_value=True))

    def _question(self, **extra: object) -> dict:
        return {**_ask(), "run_id": "run-attended", **extra}

    def _answer(self, **extra: object) -> dict:
        return {**_answered({"answer": "Yes"}), "run_id": "run-attended", **extra}

    def test_a_card_with_the_exact_session_and_run_is_linked_and_settled(self) -> None:
        card = _owner_card(
            session_id="sess-attended", run_id="run-attended", tool_use_id="tu-1", slack_ts="100.0", slack_channel="D1"
        )

        question_mirror.handle_mirror_question_to_slack(self._question())
        attended_card.handle_settle_attended_question(self._answer())

        card.refresh_from_db()
        assert (card.tool_use_id, card.answer_text, card.resolved_via) == (
            "tu-1",
            "Yes",
            DeferredQuestion.ResolvedVia.LOCAL,
        )
        assert DeferredQuestion.objects.count() == 1

    def test_foreign_and_unknown_provenance_cards_are_preserved_byte_for_byte(self) -> None:
        cards = [
            _owner_card(session_id="another-session", run_id="run-attended"),
            _owner_card(session_id="sess-attended", run_id="another-run"),
            _owner_card(session_id="", run_id=""),
        ]
        before = list(DeferredQuestion.objects.filter(pk__in=[card.pk for card in cards]).order_by("pk").values())

        question_mirror.handle_mirror_question_to_slack(self._question())
        attended_card.handle_settle_attended_question(self._answer())

        assert (
            list(DeferredQuestion.objects.filter(pk__in=[card.pk for card in cards]).order_by("pk").values()) == before
        )
        [native] = DeferredQuestion.objects.exclude(pk__in=[card.pk for card in cards])
        assert (native.audience, native.session_id, native.run_id, native.answer_text) == (
            DeferredQuestion.Audience.INTERNAL,
            "sess-attended",
            "run-attended",
            "Yes",
        )
        assert not DeferredQuestion.unmirrored_pending().exclude(pk__in=[card.pk for card in cards]).exists()

    def test_a_reused_tool_id_cannot_answer_a_foreign_session_or_run(self) -> None:
        native = DeferredQuestion.objects.create(
            question=QUESTION,
            session_id="sess-attended",
            run_id="run-attended",
            tool_use_id="tu-1",
            audience=DeferredQuestion.Audience.INTERNAL,
        )
        foreign = _owner_card(session_id="another-session", run_id="another-run", tool_use_id="tu-1")
        before = DeferredQuestion.objects.filter(pk=foreign.pk).values().get()

        attended_card.handle_settle_attended_question(self._answer())

        assert DeferredQuestion.objects.filter(pk=foreign.pk).values().get() == before
        native.refresh_from_db()
        assert native.answer_text == "Yes"

    def test_ambiguous_same_scope_cards_are_not_selected_by_their_text(self) -> None:
        cards = [_owner_card(session_id="sess-attended", run_id="run-attended") for _ in range(2)]
        before = list(DeferredQuestion.objects.filter(pk__in=[card.pk for card in cards]).order_by("pk").values())

        question_mirror.handle_mirror_question_to_slack(self._question())

        assert (
            list(DeferredQuestion.objects.filter(pk__in=[card.pk for card in cards]).order_by("pk").values()) == before
        )

    def test_settlement_without_proven_session_and_run_changes_nothing(self) -> None:
        card = _owner_card(session_id="sess-attended", run_id="run-attended", tool_use_id="tu-1")
        before = DeferredQuestion.objects.filter(pk=card.pk).values().get()

        attended_card.handle_settle_attended_question(self._answer(session_id="", run_id=""))

        assert DeferredQuestion.objects.filter(pk=card.pk).values().get() == before

    def test_same_scope_same_words_do_not_link_an_unidentified_pending_owner_decision(self) -> None:
        card = _owner_card(tool_use_id="")
        before = DeferredQuestion.objects.filter(pk=card.pk).values().get()

        question_mirror.handle_mirror_question_to_slack(self._question())
        attended_card.handle_settle_attended_question(self._answer())

        assert DeferredQuestion.objects.filter(pk=card.pk).values().get() == before
        [native] = DeferredQuestion.objects.exclude(pk=card.pk)
        assert (native.audience, native.tool_use_id, native.answer_text) == (
            DeferredQuestion.Audience.INTERNAL,
            "tu-1",
            "Yes",
        )

    def test_same_scope_same_words_do_not_reuse_an_unidentified_answered_owner_decision(self) -> None:
        card = _owner_card(tool_use_id="", slack_channel="D1", slack_ts="100.0")
        card.apply_answer("No", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        before = DeferredQuestion.objects.filter(pk=card.pk).values().get()

        with contextlib.redirect_stdout(io.StringIO()):
            denied = question_mirror.handle_mirror_question_to_slack(self._question())
        attended_card.handle_settle_attended_question(self._answer())

        assert denied is False
        assert DeferredQuestion.objects.filter(pk=card.pk).values().get() == before
        [native] = DeferredQuestion.objects.exclude(pk=card.pk)
        assert (native.audience, native.answer_text) == (DeferredQuestion.Audience.INTERNAL, "Yes")

    def test_a_new_native_call_supersedes_only_its_own_pending_native_lineage(self) -> None:
        owner = _owner_card(tool_use_id="")
        health = DeferredQuestion.record("repair-loop stalled", session_id="sess-attended", run_id="run-attended")
        before = list(DeferredQuestion.objects.filter(pk__in=[owner.pk, health.pk]).order_by("pk").values())
        question_mirror.handle_mirror_question_to_slack(self._question())
        first = DeferredQuestion.objects.get(tool_use_id="tu-1")

        question_mirror.handle_mirror_question_to_slack(self._question(tool_use_id="tu-2"))

        first.refresh_from_db()
        assert not first.is_pending
        assert first.resolved_via == DeferredQuestion.ResolvedVia.STALE
        assert list(DeferredQuestion.objects.filter(pk__in=[owner.pk, health.pk]).order_by("pk").values()) == before
        latest = DeferredQuestion.objects.get(tool_use_id="tu-2")
        assert latest.is_pending
        assert latest.audience == DeferredQuestion.Audience.INTERNAL

    def test_duplicate_prelinked_ids_in_the_same_scope_remain_unchanged(self) -> None:
        cards = [_owner_card(tool_use_id="tu-1") for _ in range(2)]
        before = list(DeferredQuestion.objects.order_by("pk").values())

        question_mirror.handle_mirror_question_to_slack(self._question())
        attended_card.handle_settle_attended_question(self._answer())

        assert list(DeferredQuestion.objects.order_by("pk").values()) == before
        assert len(cards) == 2

    def test_a_dismissed_duplicate_id_does_not_authorize_settling_the_other_row(self) -> None:
        _owner_card(tool_use_id="tu-1")
        historical = _owner_card(tool_use_id="tu-1")
        historical.mark_stale("superseded in its original producer")
        before = list(DeferredQuestion.objects.order_by("pk").values())

        question_mirror.handle_mirror_question_to_slack(self._question())
        attended_card.handle_settle_attended_question(self._answer())

        assert list(DeferredQuestion.objects.order_by("pk").values()) == before

    def test_a_unique_dismissed_call_stays_unchanged(self) -> None:
        historical = _owner_card(tool_use_id="tu-1")
        historical.mark_stale("superseded in its original producer")
        before = list(DeferredQuestion.objects.values())

        attended_card.handle_settle_attended_question(self._answer())

        assert list(DeferredQuestion.objects.values()) == before
