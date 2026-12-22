"""The owner's order to approve or merge covers what it names; a bare yes to something else records no such order."""

import json
from unittest.mock import MagicMock

from django.test import TestCase

from teatree.agents.decision import Kind
from teatree.core.answering.owner_grant_scope import card_scope
from teatree.core.models import DeferredQuestion, PullRequest, Ticket
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.ticket_dm_thread import TicketDmThread
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from teatree.loop.owner_grant_recorder import OwnerMessage, record_owner_message
from teatree.ops.models import Operator
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows, trusted
from tests._owner_channel import OWNER_SLACK_ID
from tests.factories import TicketFactory

_ISSUE = "https://gitlab.example.test/acme/tracker/-/issues/5"
_MR_A = "https://gitlab.example.test/acme/product/-/merge_requests/12"
_MR_B = "https://gitlab.example.test/acme/product/-/merge_requests/13"
_LATER = "https://gitlab.example.test/acme/product/-/merge_requests/14"
_ELSEWHERE = "https://gitlab.example.test/acme/other/-/merge_requests/13"
_QUIET_ISSUE = "https://gitlab.example.test/acme/tracker/-/issues/6"
_CHANNEL = "D1"
_THREAD = "10.000100"


def _ordered(subject: str) -> bool:
    return OwnerGrant.objects.naming(PRODUCT_APPROVAL_GATE, subject) is not None


class _TicketThread(TestCase):
    def setUp(self) -> None:
        self.ticket: Ticket = TicketFactory(issue_url=_ISSUE)
        for url, iid in ((_MR_A, "12"), (_MR_B, "13")):
            PullRequest.objects.create(ticket=self.ticket, url=url, repo="acme/product", iid=iid)
        TicketDmThread.objects.create(ticket=self.ticket, channel=_CHANNEL, root_ts=_THREAD)
        self.sent = 0
        self.slack = MagicMock()
        self.slack.user_id = OWNER_SLACK_ID
        self.slack.open_dm.return_value = "D-OWNER"
        self.slack.post_message.return_value = {"ok": True, "ts": "40.000100"}
        self.slack.get_permalink.return_value = "https://acme.slack.com/archives/D-OWNER/p40000100"

    def say(self, text: str, *, thread_ts: str = _THREAD, user: str = OWNER_SLACK_ID, ts: str = "") -> None:
        self.sent += 1
        message = OwnerMessage(
            user=user, channel=_CHANNEL, ts=ts or f"20.{self.sent:06d}", thread_ts=thread_ts, text=text
        )
        record_owner_message(overlay="acme", backend=self.slack, message=message)

    def ordered(self) -> set[str]:
        return {subject for subject in (_ISSUE, _MR_A, _MR_B, _LATER, _ELSEWHERE) if _ordered(subject)}

    def asked(self) -> list[str]:
        return [str(call.kwargs.get("text") or call.args[1]) for call in self.slack.post_message.call_args_list]


class TestHisOrderNamesWhatItCovers(_TicketThread):
    def test_a_link_orders_that_merge_request_alone_even_outside_a_thread(self) -> None:
        self.say(f"approve and merge {_MR_A}", thread_ts="")

        assert self.ordered() == {_MR_A}

    def test_a_number_in_a_ticket_thread_orders_that_merge_request_alone(self) -> None:
        self.say("yes, merge !13")

        assert self.ordered() == {_MR_B}

    def test_a_number_the_ticket_has_no_merge_request_for_orders_nothing_and_says_so(self) -> None:
        self.say("merge !99")

        assert self.ordered() == set()
        [question] = self.asked()
        assert "!99" in question

    def test_merge_it_in_a_ticket_thread_orders_the_merge_requests_the_ticket_has_then_and_no_later_one(self) -> None:
        self.say("merge it")
        PullRequest.objects.create(ticket=self.ticket, url=_LATER, repo="acme/product", iid="14")

        assert self.ordered() == {_MR_A, _MR_B}
        assert not _ordered(_LATER)

    def test_merge_it_in_a_thread_of_a_ticket_with_no_merge_request_yet_orders_nothing(self) -> None:
        self.ticket.pull_requests.all().delete()

        self.say("merge it")

        assert self.ordered() == set()

    def test_a_link_to_the_ticket_orders_the_merge_requests_it_has_open_then_and_not_the_ticket(self) -> None:
        self.say(f"approve and merge {_ISSUE}", thread_ts="")
        PullRequest.objects.create(ticket=self.ticket, url=_LATER, repo="acme/product", iid="14")

        assert self.ordered() == {_MR_A, _MR_B}
        assert self.asked() == []

    def test_a_link_to_the_ticket_never_orders_a_merge_request_of_it_that_is_settled(self) -> None:
        PullRequest.objects.filter(url=_MR_B).update(state=PullRequest.State.MERGED)

        self.say(f"approve and merge {_ISSUE}", thread_ts="")

        assert self.ordered() == {_MR_A}

    def test_merge_it_outside_any_thread_orders_nothing(self) -> None:
        self.say("merge it", thread_ts="")

        assert self.ordered() == set()


class TestAYesToSomethingElseOrdersNoMerge(_TicketThread):
    def test_a_bare_yes_or_an_order_about_something_else_in_the_thread_orders_no_merge(self) -> None:
        for text in ("yes", "ok", "approved", "approve it", "yes, do it", "merge main into the MR"):
            with self.subTest(text=text):
                self.say(text)

                assert self.ordered() == set()

    def test_the_same_words_from_anyone_but_the_owner_order_nothing(self) -> None:
        self.say(f"approve and merge {_MR_A}", user="U-SOMEONE")

        assert self.ordered() == set()

    def test_a_yes_to_a_card_about_another_question_records_no_approval_order(self) -> None:
        card = DeferredQuestion.objects.create(
            question="Rename the module?",
            audience="owner_question",
            options_json='[{"label": "Yes", "description": "I rename it", "recommended": true}]',
            evidence={"about": {"kind": "merge_request", "title": "Rename", "url": _MR_A}},
            slack_channel=_CHANNEL,
            slack_ts="30.000100",
        )

        scope = card_scope(card)
        self.say("yes", thread_ts="30.000100")

        assert scope is not None
        assert PRODUCT_APPROVAL_GATE not in scope.gates
        assert self.ordered() == set()

    def test_merge_it_under_a_card_about_a_merge_request_orders_that_one(self) -> None:
        DeferredQuestion.objects.create(
            question="This is ready.",
            audience="owner_question",
            evidence={"about": {"kind": "merge_request", "title": "Widget", "url": _MR_B}},
            slack_channel=_CHANNEL,
            slack_ts="30.000200",
        )

        self.say("merge it", thread_ts="30.000200")

        assert self.ordered() == {_MR_B}


class TestACardThatSaysItApprovesAndMergesRecordsTheOrder(_TicketThread):
    def test_its_yes_option_shows_the_act_with_the_link_and_names_the_gate(self) -> None:
        card = DeferredQuestion.objects.create(
            question="Approve and merge it for you?",
            audience="owner_question",
            options_json=json.dumps(
                [{"label": "Yes", "description": f"Lets me approve and merge {_MR_A}", "recommended": True}]
            ),
            evidence={
                "about": {"kind": "merge_request", "title": "Widget", "url": _MR_A},
                "allows_gate": PRODUCT_APPROVAL_GATE,
            },
        )

        scope = card_scope(card)

        assert scope is not None
        assert (scope.gates, scope.subject) == ((PRODUCT_APPROVAL_GATE,), _MR_A)


class TestAnOrderThatNamesNoOneMergeRequestAsksWhichOne(_TicketThread):
    def _a_second_repository_with_the_same_number(self) -> None:
        PullRequest.objects.create(ticket=self.ticket, url=_ELSEWHERE, repo="acme/other", iid="13")

    def test_a_number_matching_two_repositories_records_nothing_and_asks_once_naming_both(self) -> None:
        self._a_second_repository_with_the_same_number()

        self.say("merge !13", ts="50.000100")
        self.say("merge !13", ts="50.000100")

        assert self.ordered() == set()
        [question] = self.asked()
        assert _MR_B in question
        assert _ELSEWHERE in question

    def test_naming_the_repository_afterwards_records_that_one_order(self) -> None:
        self._a_second_repository_with_the_same_number()
        self.say("merge !13")

        self.say(f"merge {_ELSEWHERE}")

        assert self.ordered() == {_ELSEWHERE}

    def test_a_link_to_a_ticket_with_no_open_merge_request_records_nothing_and_asks(self) -> None:
        TicketFactory(issue_url=_QUIET_ISSUE)

        self.say(f"approve and merge {_QUIET_ISSUE}", thread_ts="")

        assert self.ordered() == set()
        [question] = self.asked()
        assert _QUIET_ISSUE in question

    def test_an_order_naming_a_number_and_a_link_records_the_link_and_asks_only_about_the_number(self) -> None:
        self._a_second_repository_with_the_same_number()

        self.say(f"approve and merge {_MR_A} and !13")

        assert self.ordered() == {_MR_A}
        [question] = self.asked()
        assert "!13" in question
        assert _MR_A not in question


class TestTheDecisionModelIsAskedBesideTheRule(_TicketThread):
    def test_the_rule_keeps_deciding_even_for_a_trusted_kind_and_the_model_reads_his_words_on_record(self) -> None:
        with (
            trusted(Kind.MERGE_ORDER),
            DecisionModelStub(choosing("2", {"1": 0.02, "2": 0.98})).serving("yes") as model,
        ):
            self.say("merge it")

        assert self.ordered() == {_MR_A, _MR_B}
        (body,) = model.bodies
        assert body["state"] == "The owner's message:\nmerge it"
        assert list(body["questions"]["decision"]["criteria"]) == ["orders", "no order", "unclear"]
        (row,) = recorded_rows()
        assert (row["kind"], row["used"], row["llm_choice"], row["model_choice"]) == ("merge_order", "rule", 1, 2)

    def test_an_admins_order_to_act_in_his_name_is_read_beside_the_order_rules(self) -> None:
        Operator.objects.create(gitlab_handle="owner", role="admin", slack_id=OWNER_SLACK_ID)
        with (
            trusted(Kind.ON_BEHALF_ORDER),
            DecisionModelStub(choosing("2", {"2": 0.9})).serving("yes") as model,
        ):
            self.say(f"post the findings on {_MR_A} on my behalf")

        asked = [body for body in model.bodies if "post" in body["questions"]["decision"]["criteria"]]
        assert [body["state"] for body in asked] == [f"The admin's message:\npost the findings on {_MR_A} on my behalf"]
        assert list(asked[0]["questions"]["decision"]["criteria"]) == [
            "merge",
            "approve",
            "post",
            "review",
            "revoke",
            "no order",
            "unclear",
        ]
        rows = [row for row in recorded_rows() if row["kind"] == "on_behalf_order"]
        assert [(row["used"], row["llm_choice"], row["model_choice"]) for row in rows] == [("rule", 3, 2)]

    def test_a_colleagues_words_never_reach_the_model_for_the_order_rules(self) -> None:
        with DecisionModelStub(choosing("2", {"2": 0.9})).serving("assess") as model:
            self.say(f"post the findings on {_MR_A} on my behalf", user="U-COLLEAGUE")

        assert model.bodies == []
        assert recorded_rows() == []
