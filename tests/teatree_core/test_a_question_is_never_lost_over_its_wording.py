"""A question to a person is reworded, then goes out as written; only a credential's value keeps its text back."""
# test-path: cross-cutting — the card's record, its composer, its send and the inbox a person reads it in.

import dataclasses
import json
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.urls import reverse

from teatree.core.factory.report import ReportKind
from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.card_subject import CardSubject, SubjectKind
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, KnownIssue, Session, Task, Ticket
from teatree.core.notify_question_drains import ADMIN_CHANNEL_HOLD, drain_unmirrored_deferred_questions
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.core.owner_dm.question_delivery_hold import delivery_hold
from teatree.core.question_heal import withhold
from teatree.loop.owner_card_composer import MAX_COMPOSE_FAILURES
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from tests._owner_channel import OWNER_CARD, admin_channel_set, colleague_routed, slack_on_a_wire
from tests.teatree_core._reporting_surface import open_surface
from tests.teatree_dash.signed_in import signed_in

OWN_ISSUE = "https://github.com/souliane/teatree/issues/6143"
OWN_REQUEST = "https://github.com/souliane/teatree/pull/6146"
SECRET = "glpat-fixture-value"
QUESTION = "Which widget goes first?"

#: Two cards a factory that works on its own repository raised, whose owner has no chat: neither reached him.
MAY_IT_MERGE = (
    "Should the factory be allowed to merge on this repository by itself, or will you merge the smoke test's change "
    "yourself?",
    QuestionCard(
        decision=AdminDecision.CREDENTIALS,
        checked=(
            "All checks on the change are green.",
            "A reviewer judged it safe to merge.",
            "The merge step refused: this repository does not allow factory merges.",
        ),
        blocker="I can't change repository permissions.",
        why="You asked for this merge; the merge step stops at the repository's permission for the factory to merge "
        "alone.",
        options=(
            CardOption(
                "Allow factory merges here",
                "I merge the smoke test's change at once; later changes too.",
                recommended=True,
            ),
            CardOption("You merge it yourself", "You press merge on GitHub; permissions stay as they are."),
        ),
        about=CardSubject(SubjectKind.MERGE_REQUEST, "factory-smoke-run: smoke-dogfood-20261222", OWN_REQUEST),
    ),
)
WHICH_REQUEST = (
    "Should the fixes for gate problems already on main ride in this ticket's pull request, or ship first as their own "
    "change?",
    QuestionCard(
        decision=AdminDecision.PRODUCT_SCOPE,
        checked=("The full gate run at the pushed head fails only on a stale generated page and four test entries.",),
        blocker="The ticket cannot move on until the gate run is clean.",
        why="The ticket's own checks pass, but the full gate run fails on problems that were already on the main "
        "branch.",
        options=(
            CardOption("Include them in this pull request", "Fastest: a regenerated page.", recommended=True),
            CardOption("Ship them as their own change first", "Cleaner history, but this ticket would wait."),
        ),
        about=CardSubject(SubjectKind.ISSUE, "Health: say the state of the database in plain words", OWN_ISSUE),
    ),
)


@pytest.fixture(autouse=True)
def _admin_card_channel_set() -> None:
    """These tests set the admin card channel themselves: an instance without a chat has none."""


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000001"}
    backend.fetch_thread_replies.return_value = [{"ts": "1700000000.000001", "text": "header"}]
    backend.get_permalink.return_value = "https://slack.example/archives/D-DM/p1700000000000001"
    return backend


def _worded(question: str, why: str = OWNER_CARD.why) -> str:
    return json.dumps({"decide": "ask", "reason": "only a person can say", "question": question, "why": why})


def _pass(backend: object, turn: MagicMock, *, times: int = 1) -> None:
    with patch("teatree.loop.owner_card_composer._model_turn", turn):
        for _ in range(times):
            DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()


def _posted(backend: MagicMock) -> str:
    return "\n".join(call.kwargs["text"] for call in backend.post_message.call_args_list)


def _ticket_task(issue_url: str = "") -> Task:
    ticket = Ticket.objects.create(issue_url=issue_url)
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")


def _asks(row: DeferredQuestion) -> bool:
    """Whether *row* still waits as a question to a person, as opposed to one moved off the queue."""
    row.refresh_from_db()
    return row.is_pending and row.audience == DeferredQuestion.Audience.ADMIN_QUESTION


class _Reported(TestCase):
    @pytest.fixture(autouse=True)
    def _reporting(self) -> Iterator[None]:
        for _clock, recorder in open_surface():
            self.events = recorder.events
            yield

    def _reports(self, kind: ReportKind) -> list[str]:
        return [event["fingerprint"][1] for event in self.events if event["tags"]["kind"] == kind]


class TestAnInstanceWithoutAChat(_Reported):
    def test_an_ordinary_word_or_the_projects_own_name_withholds_no_card_from_the_inbox(self) -> None:
        amy = signed_in("amy", DashRole.ADMIN)
        for question, card in (MAY_IT_MERGE, WHICH_REQUEST):
            with self.subTest(question):
                row = DeferredQuestion.record(question, card=card, composed=True, dedupe_marker=question[:30])

                drain_unmirrored_deferred_questions(user_id="U_ME", backend=_backend())

                assert _asks(row)
                assert row.composed_at is not None
                assert delivery_hold(row) == ADMIN_CHANNEL_HOLD
                assert not DeferredQuestionAudit.objects.filter(question=row).exists()
                assert f'id="card-{row.pk}"' in amy.get(reverse("dash:inbox")).text
            assert "sent_as_written" not in row.evidence

    def test_a_card_withheld_for_its_wording_before_is_asked_again(self) -> None:
        question, card = MAY_IT_MERGE
        row = DeferredQuestion.record(question, card=card, composed=True, dedupe_marker="merge:1")
        withhold(row, ["it carries sensitive wording ('permission')"])

        drain_unmirrored_deferred_questions(user_id="U_ME", backend=_backend())

        assert _asks(row)
        assert row.audits.filter(action="brought_back").count() == 1

    def test_a_card_asked_again_since_it_was_withheld_is_not_brought_back(self) -> None:
        question, card = MAY_IT_MERGE
        withheld = DeferredQuestion.record(question, card=card, composed=True, dedupe_marker="merge:1")
        withhold(withheld, ["it carries sensitive wording ('permission')"])
        again = DeferredQuestion.record(
            "May the factory merge here by itself?", card=card, composed=True, dedupe_marker="merge:1"
        )

        drain_unmirrored_deferred_questions(user_id="U_ME", backend=_backend())

        assert (_asks(withheld), _asks(again)) == (False, True)


class TestACardForOneColleague(_Reported):
    """A colleague reads the chat it is posted in, so its wording is judged, and mended before it goes out."""

    def _card(self, why: str, *, about: CardSubject | None = OWNER_CARD.about) -> DeferredQuestion:
        return DeferredQuestion.record(
            QUESTION,
            card=dataclasses.replace(OWNER_CARD, why=why, about=about),
            composed=True,
            parked_task=_ticket_task(),
        )

    def test_the_composer_words_it_again_knowing_what_was_wrong(self) -> None:
        row, backend = self._card("The factory waits for you."), _backend()
        turn = MagicMock(return_value=_worded(QUESTION, "The next step waits for you."))

        with colleague_routed():
            _pass(backend, turn, times=2)

        assert json.loads(turn.call_args.args[0])["last_refusal"] == "it names the machinery behind it ('The factory')"
        assert "The next step waits for you." in _posted(backend)
        assert "The factory waits" not in _posted(backend)
        assert _asks(row)
        assert "sent_as_written" not in row.evidence

    def test_a_card_no_rewrite_mends_goes_out_as_written_and_the_breach_is_noted_once(self) -> None:
        row, backend = self._card("The factory waits for you."), _backend()
        turn = MagicMock(return_value=_worded(QUESTION, "The factory still waits for you."))

        with colleague_routed():
            _pass(backend, turn, times=MAX_COMPOSE_FAILURES + 3)

        assert turn.call_count == MAX_COMPOSE_FAILURES - 1
        assert backend.post_message.call_count == 1
        assert "The factory waits for you." in _posted(backend)
        assert _asks(row)
        assert row.evidence["sent_as_written"] == ["it names the machinery behind it ('The factory')"]
        noted = KnownIssue.objects.get(kind=ReportKind.CARD_SENT_AS_WRITTEN)
        assert (noted.severity, noted.summary) == (
            "warning",
            f"owner card {row.pk} goes out as written, although its text breaks: it names the machinery behind it "
            "('The factory') (1 today)",
        )

    def test_the_name_of_the_project_it_is_about_is_an_ordinary_word(self) -> None:
        own = CardSubject(SubjectKind.ISSUE, "Say what teatree does", OWN_ISSUE)
        other = CardSubject(SubjectKind.ISSUE, "Say what the shop does", "https://github.com/acme/shop/issues/7")
        turn = MagicMock(return_value=None)

        for about, turns in ((own, 0), (other, 1)):
            with self.subTest(about.url), colleague_routed():
                backend = _backend()
                self._card("The text on teatree stays wrong until you choose.", about=about)

                _pass(backend, turn, times=2 - turns)

                assert (backend.post_message.call_count, turn.call_count) == (1 - turns, 0)

    def test_the_address_behind_a_link_is_not_read_as_wording(self) -> None:
        about = CardSubject(SubjectKind.ISSUE, "Say what the shop does", "https://teatree.example/acme/shop/issues/7")
        self._card("The next step waits for you.", about=about)
        backend = _backend()

        with colleague_routed():
            _pass(backend, MagicMock(return_value=None))

        assert backend.post_message.call_count == 1


class TestACardForTheAdminChannel(TestCase):
    def test_a_card_that_breaks_the_rules_of_a_message_passes_the_real_send_once_it_is_noted(self) -> None:
        card = dataclasses.replace(OWNER_CARD, checked=("The ticket's labels (Customer - <name>) were read.",))
        row = DeferredQuestion.record(QUESTION, card=card, dedupe_marker="text:1")
        backend, wire = slack_on_a_wire()

        with admin_channel_set():
            _pass(backend, MagicMock(return_value=_worded(QUESTION)), times=MAX_COMPOSE_FAILURES + 1)

        assert _asks(row)
        assert row.slack_ts
        assert "(Customer - <name>)" in wire.posts[0]
        assert any("<name>" in breach for breach in row.evidence["sent_as_written"])


class TestATextThatHoldsACredential(_Reported):
    def setUp(self) -> None:
        self.amy = signed_in("amy", DashRole.ADMIN)
        card = dataclasses.replace(
            OWNER_CARD,
            checked=(f"The runner answered with {SECRET} in its log.",),
            about=CardSubject(
                SubjectKind.ISSUE, "The runner prints its login", "https://github.com/acme/shop/issues/7"
            ),
        )
        self.row = DeferredQuestion.record(QUESTION, card=card, composed=True, dedupe_marker="secret:1")

    def _assert_the_inbox_says_it_waits_and_hides_the_text(self) -> None:
        page = self.amy.get(reverse("dash:inbox")).text
        assert f'id="kept-back-{self.row.pk}"' in page
        assert "The runner prints its login" in page
        assert f'id="card-{self.row.pk}"' not in page
        assert (SECRET in page, QUESTION in page) == (False, False)

    def test_it_is_withheld_everywhere_and_the_inbox_says_that_a_question_waits(self) -> None:
        self._assert_the_inbox_says_it_waits_and_hides_the_text()
        backend = _backend()

        with admin_channel_set():
            drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)
            drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert not _asks(self.row)
        backend.post_message.assert_not_called()
        assert self._reports(ReportKind.CARD_TEXT_REFUSED) == [str(self.row.pk)]
        self._assert_the_inbox_says_it_waits_and_hides_the_text()

    def test_the_title_is_left_out_too_when_the_credential_stands_there(self) -> None:
        about = {**self.row.evidence["about"], "title": f"The runner prints {SECRET}"}
        DeferredQuestion.objects.filter(pk=self.row.pk).update(evidence={**self.row.evidence, "about": about})

        page = self.amy.get(reverse("dash:inbox")).text

        assert f'id="kept-back-{self.row.pk}"' in page
        assert SECRET not in page

    def test_the_list_of_requests_shows_no_credential(self) -> None:
        DeferredQuestion.objects.filter(pk=self.row.pk).update(question=f"May I use {SECRET}?")

        page = self.amy.get(reverse("dash:requests")).text

        assert SECRET not in page
        assert "May I use &lt;redacted&gt;?" in page
