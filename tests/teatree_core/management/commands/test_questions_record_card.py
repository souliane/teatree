# test-path: cross-cutting — drives the questions command through the card checks in teatree.core.modelkit.
"""``t3 teatree questions record`` records an owner question only as a short, plain card."""

import io
import json
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import OWNER_QUESTION_ROUTE, AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard, word_count
from teatree.core.models import PullRequest, Session, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import options_digest
from tests._owner_channel import assert_a_plain_card

_OPTIONS = [
    {"label": "Rotate it", "description": "I rotate the token today.", "recommended": True},
    {"label": "Leave it", "description": "I keep the current token."},
]
_WHY = "The token expires soon and nobody owns its rotation."
_BLOCKER = "Only the owner can approve a new credential."


def _record(question: str, *flags: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        call_command("questions", "record", question, *flags, stdout=out, stderr=err)
    except SystemExit as exit_:
        code = int(exit_.code or 0)
    return code, out.getvalue(), err.getvalue()


_SUBJECT = "The deploy token rotation"


def _complete(
    *,
    options: list[dict[str, object]] | None = None,
    subject: tuple[str, ...] | None = None,
    decision: str = "credentials",
) -> tuple[str, ...]:
    return (
        *(("--subject-title", _SUBJECT) if subject is None else subject),
        "--decision",
        decision,
        "--checked",
        "The runbook names no rotation owner.",
        "--why",
        _WHY,
        "--blocker",
        _BLOCKER,
        "--options",
        json.dumps(_OPTIONS if options is None else options),
    )


class TestAJargonQuestionIsRefused(TestCase):
    def test_a_jargon_question_is_refused_and_names_each_token(self) -> None:
        unmarked = [{"label": "Yes", "description": "I go ahead."}, {"label": "No", "description": "I stop."}]
        question = "Is widget_count (101, 102, 103) ready under rule 1 and ticket 104 and #105, or is it deferred?"

        code, out, err = _record(
            question,
            "--decision",
            "irreversible",
            "--checked",
            "The count was read from the log.",
            "--why",
            "The count decides the next step.",
            "--options",
            json.dumps(unmarked),
        )

        assert code == 2
        assert out == ""
        assert not DeferredQuestion.objects.exists()
        for token in ("widget_count", "101, 102, 103", "rule 1", "ticket 104", "#105", "deferred"):
            assert token in err, token
        assert "the blocker is required" in err
        assert "mark exactly one option as recommended" in err
        assert OWNER_QUESTION_ROUTE in err


class TestACompleteCardIsRecorded(TestCase):
    def test_record_attaches_latest_session_of_invoking_ticket(self) -> None:
        ticket = Ticket.objects.create(short_description="Question subject")
        Session.objects.create(ticket=ticket)
        latest = Session.objects.create(ticket=ticket)
        with patch("teatree.core.management.commands.questions.resolve_invoking_ticket", return_value=ticket):
            code, _out, _err = _record(
                "Can I rotate the deploy token?", *_complete(subject=(), decision="irreversible")
            )

        assert code == 0
        row = DeferredQuestion.objects.get()
        assert row.task_session_id == latest.pk
        assert row.evidence["about"] == {"kind": "ticket", "title": f"ticket {ticket.pk} (Question subject)"}

    def test_a_card_that_allows_the_note_gate_is_recorded_about_the_issue_it_names(self) -> None:
        url = "https://code.acme.test/acme/widgets/-/issues/9"
        subject = ("--subject-url", url, "--subject-title", "Stale responses in decision loading")

        code, _out, err = _record(
            "May I post the note?", *_complete(subject=subject), "--allows-gate", "raw_issue_write"
        )

        assert code == 0, err
        row = DeferredQuestion.objects.get()
        assert (row.evidence["allows_gate"], row.evidence["about"]["url"]) == ("raw_issue_write", url)
        assert f"Lets me post a note on {url}" in row.options_json

    def test_a_card_that_allows_a_gate_without_naming_its_issue_is_refused(self) -> None:
        code, _out, err = _record("May I post the note?", *_complete(), "--allows-gate", "raw_issue_write")

        assert code == 2
        assert "pass --subject-url" in err
        assert not DeferredQuestion.objects.exists()

    def test_a_permission_or_a_post_names_what_it_is_for_and_never_defaults_to_the_invoking_ticket(self) -> None:
        ticket = Ticket.objects.create(short_description="Question subject")
        for decision in ("credentials", "public_post"):
            with (
                self.subTest(decision),
                patch("teatree.core.management.commands.questions.resolve_invoking_ticket", return_value=ticket),
            ):
                code, out, err = _record("May I post the note?", *_complete(subject=(), decision=decision))

            assert (code, out) == (2, "")
            assert "--subject-url <its link>" in err
            assert "never your own ticket by default" in err
            assert not DeferredQuestion.objects.exists()

    def test_with_no_subject_and_no_ticket_the_card_is_refused_naming_what_is_missing(self) -> None:
        code, out, err = _record("Can I rotate the deploy token?", *_complete(subject=()))

        assert code == 2
        assert out == ""
        assert "the card names no subject: pass --subject-url <its link> --subject-title" in err
        assert not DeferredQuestion.objects.exists()

    def test_an_invoking_ticket_without_a_session_still_names_the_subject(self) -> None:
        ticket = Ticket.objects.create(short_description="Question subject")
        with patch("teatree.core.management.commands.questions.resolve_invoking_ticket", return_value=ticket):
            code, _out, err = _record("Can I rotate the deploy token?", *_complete(subject=(), decision="irreversible"))

        assert code == 0, err
        about = DeferredQuestion.objects.get().evidence["about"]
        assert about == {"kind": "ticket", "title": f"ticket {ticket.pk} (Question subject)"}

    def test_a_subject_url_names_the_merge_request_and_a_colleagues_is_refused(self) -> None:
        url = "https://code.acme.test/acme/widgets/pull/9"
        code, _out, _err = _record(
            "Can I rotate the deploy token?",
            *_complete(subject=("--subject-url", url, "--subject-title", "Show the delivery date")),
        )
        assert code == 0
        assert DeferredQuestion.objects.get().evidence["about"] == {
            "kind": "merge_request",
            "title": "Show the delivery date",
            "url": url,
        }
        Ticket.objects.create(issue_url=url.replace("/9", "/10"), role=Ticket.Role.REVIEWER)

        code, _out, err = _record("May I approve it?", *_complete(subject=("--subject-url", url.replace("/9", "/10"))))

        assert code == 2
        assert "reviewed, commented on and approved by the factory" in err

    def test_a_legacy_colleague_review_is_refused_even_with_a_title(self) -> None:
        url = "https://code.acme.test/acme/widgets/pull/10"
        reviewer = Ticket.objects.create(issue_url=url, role=Ticket.Role.REVIEWER)
        assert reviewer.overlay == ""

        code, _out, err = _record(
            "May I approve it?", *_complete(subject=("--subject-url", url, "--subject-title", "Show the delivery date"))
        )

        assert code == 2
        assert "reviewed, commented on and approved by the factory" in err
        assert not DeferredQuestion.objects.exists()

    def test_a_link_uses_the_invoking_tickets_scope_for_its_title(self) -> None:
        url = "https://code.acme.test/acme/widgets/pull/10"
        foreign = Ticket.objects.create(overlay="t3-acme", short_description="Fix the rounding")
        PullRequest.objects.create(ticket=foreign, url=url, repo="acme/widgets", iid="10")
        invoking = Ticket.objects.create(overlay="t3-globex", short_description="Show the delivery date")

        with (
            patch.dict("os.environ", {"T3_OVERLAY_NAME": foreign.overlay}),
            patch("teatree.core.management.commands.questions.resolve_invoking_ticket", return_value=invoking),
        ):
            code, _out, err = _record("May I approve it?", *_complete(subject=("--subject-url", url)))

        assert code == 2
        assert "the card names no subject title" in err
        assert not DeferredQuestion.objects.exists()

    def test_the_card_is_stored_and_reads_plainly(self) -> None:
        code, out, _err = _record("Can I rotate the deploy token?", *_complete())

        assert code == 0
        [row] = list(DeferredQuestion.owner_pending())
        assert f"recorded #{row.pk}." in out
        assert row.evidence["why"] == _WHY
        assert row.evidence["blocker"] == _BLOCKER
        assert row.evidence["checked"] == ["The runbook names no rotation owner."]
        assert json.loads(row.options_json) == _OPTIONS
        assert row.options_hash == options_digest(_OPTIONS)
        text = assert_a_plain_card(row, _BLOCKER)
        assert "- The runbook names no rotation owner." in text
        assert text.splitlines()[:4] == [f"ref: question {row.pk}", _SUBJECT, "", "Can I rotate the deploy token?"]

    def test_a_card_without_options_asks_for_a_reply_in_the_thread(self) -> None:
        flags = tuple(flag for flag in _complete() if flag != json.dumps(_OPTIONS))[:-1]

        code, _out, _err = _record("Can I rotate the deploy token?", *flags)

        assert code == 0
        [row] = list(DeferredQuestion.owner_pending())
        assert row.options_json == ""
        assert row.options_hash == ""

    def test_the_default_marker_is_the_decision_and_the_question_fingerprint(self) -> None:
        _record("Can I rotate the deploy token?", *_complete())
        _record("Can I rotate the deploy token?", *_complete())

        assert DeferredQuestion.objects.count() == 1


def _four_options_totalling(question: str, words: int) -> list[dict[str, object]]:
    """Four options whose rows bring the words the card limit counts to exactly *words*."""
    options: list[dict[str, object]] = [
        {"label": f"Option {name}", "description": "I do it.", "recommended": name == "A"} for name in "ABCD"
    ]
    card = QuestionCard(
        about=CardSubject.factory("The widget rollout plan"),
        decision=AdminDecision.CREDENTIALS,
        checked=("x",),
        blocker="b",
        why=_WHY,
        options=tuple(
            CardOption(str(o["label"]), str(o["description"]), recommended=bool(o["recommended"])) for o in options
        ),
    )
    padding = words - word_count(card.view(question).limited_words())
    for index, option in enumerate(options):
        option["description"] = "I do it." + " ok" * (padding // 4 + (index < padding % 4))
    return options


class TestTheCardIsCappedAt120Words(TestCase):
    QUESTION = "Can I rotate the deploy token?"

    def test_a_card_of_exactly_120_words_records(self) -> None:
        code, _out, err = _record(self.QUESTION, *_complete(options=_four_options_totalling(self.QUESTION, 120)))

        assert code == 0, err
        assert DeferredQuestion.owner_pending().count() == 1

    def test_a_card_of_121_words_is_refused_naming_its_count_and_the_limit(self) -> None:
        code, _out, err = _record(self.QUESTION, *_complete(options=_four_options_totalling(self.QUESTION, 121)))

        assert code == 2
        assert "the card is 121 words; at most 120" in err
        assert not DeferredQuestion.objects.exists()


class TestListJsonCarriesTheCard(TestCase):
    def test_marker_audience_and_evidence_are_listed(self) -> None:
        _record("Can I rotate the deploy token?", *_complete())
        out = io.StringIO()

        call_command("questions", "list", "--json", stdout=out)

        [listed] = json.loads(out.getvalue())
        assert listed["audience"] == "owner_question"
        assert listed["dedupe_marker"].startswith("credentials:")
        assert listed["evidence"]["blocker"] == _BLOCKER


class TestAnInvalidOptionsListIsRefused(TestCase):
    def test_options_that_are_not_a_json_list_are_refused(self) -> None:
        flags = list(_complete())
        flags[-1] = "not json"

        code, _out, err = _record("Can I rotate the deploy token?", *flags)

        assert code == 2
        assert "--options must be a JSON list" in err
        assert not DeferredQuestion.objects.exists()


class TestAnActionMarkerIsReserved(TestCase):
    def test_a_reserved_owner_action_marker_is_refused(self) -> None:
        code, _out, err = _record("May I act?", "--dedupe-marker", "owner-action:attest:fake", *_complete())

        assert code == 2
        assert "reserved" in err
        assert not DeferredQuestion.objects.exists()
