"""An agent's card asking to use something for its own work is settled by the admin's recorded standing rule."""

import pytest
from django.test import TestCase

from teatree.core.answering.agent_needs import STANDING_RULE_SUBJECT, settle_need, states_the_standing_rule
from teatree.core.answering.grant_answer import OWNER_QUESTION_GATE
from teatree.core.answering.record_settling import settle_before_recording
from teatree.core.asking.defaults import AGENTS_GET_CREDENTIALS
from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.card_subject import CardSubject, SubjectKind
from teatree.core.modelkit.owner_action import ActionRequest, OwnerActionKind
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, PullRequest, Session, Ticket
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant

STANDING_RULE = "the agents must be given whatever they need for their own work"
QUESTION = "May I use the project deploy token to read the failing job log?"
ISSUE = "https://gitlab.com/acme/web/-/issues/12"


def _record_standing_rule(quote: str = STANDING_RULE) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote=quote,
        source="slack:D1:1765180000.000100",
        recorded_by="listener:U1",
        scope=GrantScope(gates=(OWNER_QUESTION_GATE,), subject=STANDING_RULE_SUBJECT),
        witness=GrantWitness(quote_found=True),
    )


def _card(
    *,
    about: CardSubject | None,
    decision: AdminDecision = AdminDecision.CREDENTIALS,
    action: ActionRequest | None = None,
    options: tuple[CardOption, ...] = (),
) -> QuestionCard:
    return QuestionCard(
        decision=decision,
        checked=("The job log needs the project token.",),
        blocker="The review waits on the log.",
        why="The token is the only way to read the log.",
        about=about,
        action=action,
        options=options,
    )


class TestAnAgentsOwnNeed(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=ISSUE)
        self.session = Session.objects.create(ticket=self.ticket, overlay="t3-teatree")
        self.own = CardSubject.issue(ISSUE, "Fix the login page")

    def test_with_the_standing_rule_recorded_it_is_settled_with_no_card(self) -> None:
        grant = _record_standing_rule()

        told = settle_before_recording(QUESTION, _card(about=self.own), "", self.session)

        assert told is not None
        assert AGENTS_GET_CREDENTIALS.answer in told
        assert STANDING_RULE in told
        row = DeferredQuestion.objects.get()
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.answer_text == AGENTS_GET_CREDENTIALS.answer
        assert row.evidence["rule"] == f"owner grant {grant.pk}"
        assert not DeferredQuestion.owner_pending().exists()

    def test_without_the_standing_rule_it_is_left_to_be_asked_as_before(self) -> None:
        assert settle_before_recording(QUESTION, _card(about=self.own), "", self.session) is None
        assert not DeferredQuestion.objects.exists()

    def test_a_card_about_the_tickets_own_merge_request_is_settled(self) -> None:
        _record_standing_rule()
        url = "https://gitlab.com/acme/web/-/merge_requests/7"
        PullRequest.objects.create(ticket=self.ticket, url=url, repo="acme/web", iid="7")

        assert settle_need(QUESTION, _card(about=CardSubject.merge_request(url, "Fix login")), self.ticket) is not None

    def test_a_card_about_a_ticket_subject_is_not_the_agents_own_work(self) -> None:
        _record_standing_rule()
        about = CardSubject(SubjectKind.TICKET, "Fix the login page", ISSUE)

        assert settle_need(QUESTION, _card(about=about), self.ticket) is None

    def test_a_card_about_someone_elses_work_is_left_to_be_asked(self) -> None:
        _record_standing_rule()
        other = CardSubject.issue("https://gitlab.com/acme/web/-/issues/99", "Another team's issue")

        assert settle_need(QUESTION, _card(about=other), self.ticket) is None

    def test_a_card_asking_only_to_read_or_use_a_credential_is_settled(self) -> None:
        _record_standing_rule()

        for question in (
            "May I read job log 3 with the project token?",
            "May I use the forge token for this merge request?",
            "Can I use the token on !12?",
            "May I access the CI variables to read the job log?",
        ):
            with self.subTest(question=question):
                assert settle_need(question, _card(about=self.own), self.ticket) is not None

    def test_a_card_asking_more_than_to_read_or_use_a_credential_keeps_its_path(self) -> None:
        _record_standing_rule()

        for question in (
            "Should I rotate and widen every token, then send it to production?",
            "May I put the token in the merge request description?",
            "May I rotate the deploy key?",
            "May I use the token to post a comment on !12?",
            "May I use the deploy key to push to main?",
            "May I read the token and paste it in the issue?",
            "May I use the token in the MR description?",
            "May I create a new token with write scope?",
        ):
            with self.subTest(question=question):
                assert settle_need(question, _card(about=self.own), self.ticket) is None

    def test_a_card_whose_option_sends_or_changes_keeps_its_path(self) -> None:
        _record_standing_rule()
        options = (CardOption("Yes", "Paste the token into the merge request description."), CardOption("No", "Wait."))

        assert settle_need(QUESTION, _card(about=self.own, options=options), self.ticket) is None

    def test_eligibility_needs_the_cards_structure_as_well(self) -> None:
        _record_standing_rule()

        assert settle_need(QUESTION, _card(about=self.own, decision=AdminDecision.PUBLIC_POST), self.ticket) is None
        assert settle_need(QUESTION, _card(about=None), self.ticket) is None
        assert settle_need(QUESTION, _card(about=self.own), None) is None

    def test_an_owner_action_card_is_never_settled_this_way(self) -> None:
        _record_standing_rule()
        action = ActionRequest(kind=OwnerActionKind.ESCAPE, target="gate_bypass", binding="b", scope={})

        assert settle_need(QUESTION, _card(about=self.own, action=action), self.ticket) is None

    def test_a_card_with_problems_is_not_settled(self) -> None:
        _record_standing_rule()

        assert settle_before_recording("not a question", _card(about=self.own), "", self.session) is None
        assert not DeferredQuestion.objects.exists()

    def test_a_standing_rule_whose_quote_was_not_found_opens_nothing(self) -> None:
        OwnerGrant.objects.record(
            quote=STANDING_RULE,
            source="slack:D1:1765180000.000100",
            recorded_by="listener:U1",
            scope=GrantScope(gates=(OWNER_QUESTION_GATE,), subject=STANDING_RULE_SUBJECT),
            witness=GrantWitness(quote_found=False),
        )

        assert settle_need(QUESTION, _card(about=self.own), self.ticket) is None

    def test_a_recorded_rule_that_is_only_part_of_the_rule_settles_nothing(self) -> None:
        _record_standing_rule("agents must be given everything for read access only")

        assert settle_need(QUESTION, _card(about=self.own), self.ticket) is None


@pytest.mark.parametrize(
    "words",
    [
        STANDING_RULE,
        "factory: the agents and the coordinator must be given anything they need for their work",
        "The release is today. The coordinator must be allowed to do anything",
        "factory: agents must be given whatever they need",
    ],
)
def test_the_whole_rule_is_recognised(words: str) -> None:
    assert states_the_standing_rule(words)


@pytest.mark.parametrize(
    "words",
    [
        "The coordinator should be allowed anything it needs for reading; writing credentials stays mine",
        "agents must be given everything for read access only",
        "agents must be given anything they need. Writing credentials stays mine.",
        "For reading only, agents must be given anything they need",
        "agents must not be given anything they need",
        "must agents be given anything they need?",
    ],
)
def test_a_limited_or_partial_sentence_is_not_the_rule(words: str) -> None:
    assert not states_the_standing_rule(words)
