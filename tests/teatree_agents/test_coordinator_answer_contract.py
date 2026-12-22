"""The coordinator's answer contract: eight lines, no question in prose, a promise that names its row."""

import json
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import AttemptUsage, pre_record_verdict, record_result_envelope
from teatree.agents.coordinator_answer_contract import MAX_CHARS, MAX_LINES, check, contract_problem, repaired_reply
from teatree.agents.result_schema import check_evidence
from teatree.agents.runner_outcomes import outcome_envelope
from teatree.agents.runner_refusal_feedback import refusal_follow_up
from teatree.agents.runner_stream import HarnessOutcome
from teatree.config.phase_names import REVIEW_PHASES
from teatree.core.models import DeferredQuestion, EscalationRequest, Session, Task, Ticket
from teatree.core.owner_dm.dashboard_channel import DASHBOARD_CHANNEL
from tests._owner_channel import owner_stop
from tests.teatree_agents._sdk_fake import result_message

_REFUSAL = "missing required evidence for phase 'coordinating'"


def _lines(count: int) -> str:
    return "\n".join(f"line {number}" for number in range(1, count + 1))


class TestTheLengthContract:
    def test_eight_short_lines_keep_it(self) -> None:
        assert MAX_LINES == 8
        assert contract_problem(_lines(8)) == ""

    def test_a_ninth_line_breaks_it(self) -> None:
        assert contract_problem(_lines(9))

    def test_the_character_limit_breaks_it(self) -> None:
        assert MAX_CHARS == 700
        assert contract_problem("x" * MAX_CHARS) == ""
        assert contract_problem("x" * (MAX_CHARS + 1))

    def test_the_wording_holds_no_count_so_one_rewrite_is_asked_for(self) -> None:
        assert contract_problem(_lines(9)) == contract_problem(_lines(40))


_BASELINE = Path(__file__).parents[2] / "evals" / "fixtures" / "coordinator_replay_baseline.json"


def _measured(lines: int, chars: int) -> str:
    return "\n".join(["x" * (chars - 2 * (lines - 1)), *["x"] * (lines - 1)])


class TestTheCheckWP5Calls:
    def test_a_short_plain_reply_with_its_action_id_has_no_problem(self) -> None:
        assert check("Filed it as TODO-12. Nothing blocks.") == []

    def test_eight_of_the_ten_recorded_answers_are_refused(self) -> None:
        recorded = json.loads(_BASELINE.read_text(encoding="utf-8"))

        refused = [answer for answer in recorded if check(_measured(answer["lines"], answer["chars"]))]

        assert len(refused) == 8

    def test_a_question_in_prose_is_refused_and_named_as_a_card(self) -> None:
        problems = check("The export is queued as TODO-3.\nStart with the invoices?")

        assert len(problems) == 1
        assert "card" in problems[0]

    def test_a_link_with_a_query_string_is_no_question(self) -> None:
        assert check("Here: <https://example.com/a?b=1|the run> and https://example.com/c?d=2") == []

    @pytest.mark.parametrize(
        "promise",
        ["I will file it.", "I'll look at the pipeline.", "I am going to open the ticket.", "Fixing it later."],
    )
    def test_a_promise_without_the_id_of_its_row_is_refused(self, promise: str) -> None:
        assert len(check(promise)) == 1

    @pytest.mark.parametrize(
        "promise",
        [
            "I will file it under TODO-41.",
            "I'll answer on card 7.",
            "I will follow it on #12 (the import fix).",
            "I will report on <https://gitlab.com/x/y/-/issues/9|the issue>.",
        ],
    )
    def test_a_promise_that_names_its_row_is_kept(self, promise: str) -> None:
        assert check(promise) == []

    @pytest.mark.parametrize(
        "line",
        [
            "Whether the import fix is on origin/main: not checked.",
            "The merge request pipeline was not checked.",
            "A start lease may add up to an hour (not checked).",
        ],
    )
    def test_not_checked_is_refused_for_what_a_tool_reads_or_with_no_reason(self, line: str) -> None:
        assert len(check(line)) == 1

    def test_not_checked_is_kept_for_what_no_tool_reads_when_the_reply_says_why(self) -> None:
        assert check("The test server was not checked because no tool here reaches it.") == []

    def test_a_factory_word_an_admin_cannot_read_is_refused(self) -> None:
        assert len(check("The fix needs rework before it merges.")) == 1

    def test_every_broken_rule_is_listed_once(self) -> None:
        assert len(check(f"{_lines(9)}\nI will do it later?")) == 3


def _coordinating_task() -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, overlay="acme")
    session = Session.objects.create(ticket=ticket, agent_id="coordinating")
    return Task.objects.create(ticket=ticket, session=session, phase="coordinating")


def _finished(answer: dict[str, object], **result: object) -> HarnessOutcome:
    envelope = {"summary": "answered", "answer": answer, **result}
    return HarnessOutcome(
        agent_text=json.dumps(envelope), result_message=result_message(), stuck_reason=None, tool_calls=1
    )


def _follow_up(task: Task, outcome: HarnessOutcome, phase: str = "coordinating"):
    return refusal_follow_up(task, outcome, phase=phase, harness="claude_sdk", route_candidate_index=None)


class TestTheSessionRewritesOnce(TestCase):
    def test_a_nine_line_answer_earns_a_follow_up_the_agent_can_fix(self) -> None:
        follow_up = _follow_up(_coordinating_task(), _finished({"text": _lines(9)}))

        assert follow_up is not None
        assert follow_up.error.startswith(_REFUSAL)
        assert follow_up.kind == "evidence_missing"

    def test_the_same_error_comes_back_for_a_longer_answer_so_the_rewrite_is_asked_once(self) -> None:
        task = _coordinating_task()

        short = _follow_up(task, _finished({"text": _lines(9)}))
        long = _follow_up(task, _finished({"text": _lines(30)}))

        assert short is not None
        assert long is not None
        assert short.error == long.error

    def test_the_recorder_never_refuses_on_length_so_the_cut_can_post(self) -> None:
        task = _coordinating_task()
        outcome = _finished({"text": _lines(9)})
        verdict = pre_record_verdict(
            task,
            outcome_envelope(task, outcome, phase="coordinating").result,
            phase="coordinating",
            usage=AttemptUsage(selected_harness="claude_sdk", route_candidate_index=None, tool_calls=1),
            envelope_parsed=True,
        )

        assert verdict.error == ""

    def test_eight_lines_and_every_other_phase_earn_none(self) -> None:
        task = _coordinating_task()

        assert _follow_up(task, _finished({"text": _lines(8)})) is None
        assert _follow_up(task, _finished({"text": _lines(9)}), phase="answering") is None


_ADMIN_QUESTION = "Use the new deploy key for the stage server?"


class TestAnUnsureReadingAsksOneCard(TestCase):
    def ask(self, text: str, *, card: bool = False, **reading: object):
        stop = owner_stop(_ADMIN_QUESTION) if card else {}
        return _follow_up(_coordinating_task(), _finished({"text": text, "reading": reading}, **stop))

    def test_a_stop_flag_with_no_card_is_no_card(self) -> None:
        bare = {"needs_user_input": True}

        follow_up = _follow_up(
            _coordinating_task(), _finished({"text": "I asked you.", "reading": {"kind": "unclear"}}, **bare)
        )

        assert follow_up is not None
        assert "card" in follow_up.error

    def test_the_card_of_a_coordinating_turn_reaches_the_admin_and_holds_for_nobody_else(self) -> None:
        task = _coordinating_task()
        answer = {"text": "I asked you on the card below.", "reading": {"kind": "unclear", "sure": False}}

        record_result_envelope(task, {"summary": "asked", "answer": answer, **owner_stop(_ADMIN_QUESTION)})

        assert DeferredQuestion.owner_pending().filter(question=_ADMIN_QUESTION, parked_task=task).count() == 1
        assert not EscalationRequest.objects.exists()

    def test_an_unclear_reading_with_no_card_earns_a_follow_up(self) -> None:
        follow_up = self.ask("Waiting for you.", kind="unclear", sure=True)

        assert follow_up is not None
        assert follow_up.error.startswith(_REFUSAL)
        assert "card" in follow_up.error

    def test_an_unsure_reading_with_no_card_earns_a_follow_up(self) -> None:
        assert self.ask("Waiting for you.", kind="one_off", sure=False)

    def test_an_unclear_reading_that_asks_on_a_card_earns_none(self) -> None:
        assert self.ask("I asked you on the card below.", card=True, kind="unclear", sure=False) is None

    def test_a_question_in_the_text_is_refused_even_with_the_card(self) -> None:
        follow_up = self.ask("Do you mean today only?", card=True, kind="unclear", sure=False)

        assert follow_up is not None
        assert "card" in follow_up.error

    def test_a_sure_reading_needs_no_card(self) -> None:
        assert self.ask("Done.", kind="standing_rule", sure=True) is None


@pytest.mark.django_db
class TestTheTurnEndUsesTheSameCheck:
    @pytest.mark.parametrize(
        "text", ["Whether it is on origin/main: not checked.", "I will look at it.", "Shall I start it?"]
    )
    def test_each_rule_of_the_check_earns_one_rewrite(self, text: str) -> None:
        follow_up = _follow_up(_coordinating_task(), _finished({"text": text}))

        assert follow_up is not None
        assert follow_up.error == f"{_REFUSAL}: {'; '.join(check(text))}"


class TestAPromiseNamesItsRow:
    def check(self, items: object) -> str:
        return check_evidence({"summary": "x", "answer": {"text": "Filed."}, "open_items": items}, "coordinating")

    @pytest.mark.parametrize("blank", ["", "  ", None])
    def test_an_entry_without_an_id_is_accepted_for_the_recorder_to_file(self, blank: object) -> None:
        assert self.check([{"what": "file the ticket"}, {"what": "file the ticket", "id": blank}]) == ""

    def test_an_entry_that_names_its_row_is_kept(self) -> None:
        assert self.check([{"what": "file the ticket", "id": "TODO-12"}]) == ""

    def test_no_open_items_is_no_promise(self) -> None:
        assert self.check([]) == ""
        assert check_evidence({"summary": "x", "answer": {"text": "Filed."}}, "coordinating") == ""


_NO_REPLY = "they thanked the agent for the merge; nothing useful to add"


@pytest.mark.django_db
class TestANoReplyTurn:
    def refusal(self, answer: dict[str, object], **result: object):
        return _follow_up(_coordinating_task(), _finished(answer, **result))

    def test_no_reply_with_its_reason_is_a_complete_coordinating_result(self) -> None:
        assert check_evidence({"summary": "x", "answer": {"no_reply": _NO_REPLY}}, "coordinating") == ""
        assert self.refusal({"no_reply": _NO_REPLY}) is None

    def test_a_blank_no_reply_is_no_result(self) -> None:
        assert check_evidence({"summary": "x", "answer": {"no_reply": "  "}}, "coordinating").startswith(_REFUSAL)

    def test_a_message_not_for_it_needs_no_card_even_when_its_reading_is_unsure(self) -> None:
        assert self.refusal({"no_reply": _NO_REPLY, "reading": {"kind": "unclear", "sure": False}}) is None

    def test_a_reply_and_a_no_reply_at_once_are_refused(self) -> None:
        follow_up = self.refusal({"text": "Done.", "no_reply": _NO_REPLY})

        assert follow_up is not None
        assert "either" in follow_up.error

    def test_a_turn_that_acts_replies_with_what_it_did(self) -> None:
        follow_up = self.refusal({"no_reply": _NO_REPLY}, actions=[{"kind": "unbind_thread"}])

        assert follow_up is not None
        assert "reply" in follow_up.error

    def test_the_reason_is_one_line(self) -> None:
        follow_up = self.refusal({"no_reply": f"{_NO_REPLY}\nand more"})

        assert follow_up is not None
        assert "one line" in follow_up.error


class TestAReferenceRendersAsItsLink(TestCase):
    _MR = "https://gitlab.example.test/acme/client/-/merge_requests/18"
    _ISSUE = "https://gitlab.example.test/acme/factory/-/work_items/54"

    def test_a_bare_reference_asks_for_its_full_link_before_the_reply_is_sent(self) -> None:
        [problem] = check("Same dead end as !18, tracked in #54.")

        assert "!18" in problem
        assert "#54" in problem

    def test_a_reference_written_as_its_link_keeps_the_reply(self) -> None:
        assert check(f"Same dead end as <{self._MR}|!18>, tracked in <{self._ISSUE}|#54>.") == []

    def test_a_reference_naming_one_stored_item_is_linked_with_its_title_and_never_dropped(self) -> None:
        Ticket.objects.create(issue_url=self._MR, role=Ticket.Role.REVIEWER, short_description="Customer table")
        Ticket.objects.create(issue_url=self._ISSUE, short_description="Owner orders on Slack")

        reply = repaired_reply("Same dead end as !18, tracked in #54.")

        assert reply == (
            f"Same dead end as <{self._MR}|!18 (Customer table)>, "
            f"tracked in <{self._ISSUE}|#54 (Owner orders on Slack)>."
        )

    def test_a_running_review_links_its_task_and_ticket_to_the_exact_merge_request(self) -> None:
        ticket = Ticket.objects.create(issue_url=self._MR, role=Ticket.Role.REVIEWER)
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")

        for ref in (f"task {task.pk}", f"ticket #{ticket.pk}"):
            assert repaired_reply(f"Its review is running ({ref}).") == f"Its review is running (<{self._MR}|review>)."

        queued = repaired_reply(f"Queued a delta review on its existing review ticket (ticket {ticket.pk}).")
        assert queued == f"Queued a delta review on its existing review ticket (<{self._MR}|review>)."

    def test_each_review_phase_resolves_the_task_of_a_running_review(self) -> None:
        ticket = Ticket.objects.create(issue_url=self._MR, role=Ticket.Role.REVIEWER)
        for phase in sorted(REVIEW_PHASES):
            session = Session.objects.create(ticket=ticket, agent_id=phase)
            task = Task.objects.create(ticket=ticket, session=session, phase=phase)
            reply = repaired_reply(f"Its review is already running (task {task.pk}).")
            assert reply == f"Its review is already running (<{self._MR}|review>)."

    def test_an_issue_aside_still_names_the_issue_even_when_a_review_has_its_number(self) -> None:
        Ticket.objects.create(issue_url=self._ISSUE, issue_number="54")
        for collision in (False, True):
            if collision:
                Ticket.objects.create(pk=54, issue_url=self._MR, role=Ticket.Role.REVIEWER)
            assert repaired_reply("Fix shipped (ticket #54).") == f"Fix shipped (ticket <{self._ISSUE}|#54>)."
            assert repaired_reply("After review, we shipped the fix (ticket #54).") == (
                f"After review, we shipped the fix (ticket <{self._ISSUE}|#54>)."
            )

    def test_a_missing_review_leaves_no_empty_aside_or_guess(self) -> None:
        assert repaired_reply("Its review is running (task 991100).") == "Its review is running."
        assert repaired_reply(f"See <{self._MR}|review (task 991100)>.") == f"See <{self._MR}|review (task 991100)>."

    def test_a_number_two_repositories_share_is_not_guessed(self) -> None:
        Ticket.objects.create(issue_url=self._MR, role=Ticket.Role.REVIEWER)
        Ticket.objects.create(issue_url="https://gitlab.example.test/acme/other/-/merge_requests/18")

        assert "gitlab.example.test" not in repaired_reply("Same dead end as !18.")

    def test_a_title_cannot_break_out_of_its_link(self) -> None:
        Ticket.objects.create(issue_url=self._MR, role=Ticket.Role.REVIEWER, short_description="a <b>|c & d")

        assert repaired_reply("See !18.") == f"See <{self._MR}|!18 (a &lt;b&gt;❘c &amp; d)>."


class TestAnAnswerOnTheDashboardKeepsItsWords(TestCase):
    _WRITTEN = "Two loops are held off: `docs_refresh`, `evals`. `t3 loops list` returned page a1b2c3d4e5f6."

    def test_code_stays_where_the_channel_shows_it_as_code(self) -> None:
        assert repaired_reply(self._WRITTEN, channel=DASHBOARD_CHANNEL) == self._WRITTEN

    def test_a_chat_reply_still_says_it_in_plain_words(self) -> None:
        assert "docs_refresh" not in repaired_reply(self._WRITTEN, channel="D-OWNER")
