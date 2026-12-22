"""Every owner card names what it is about: given by its producer, or read from the ticket its question waits on."""

import dataclasses
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.modelkit.card_subject import COLLEAGUE_REFUSAL, CardSubject, SubjectKind
from teatree.core.modelkit.review_origin import ORIGIN_KEY, OWN
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.models.owner_card_recording import MISSING_SUBJECT, OVERLAY_KEY, with_card_overlay
from teatree.core.models.owner_card_subject import TicketReferences, merge_request_subject
from teatree.core.owner_question_message import render_text
from tests._owner_channel import OWNER_CARD

_ISSUE = "https://gitlab.com/acme/web/-/issues/709"
_MR = "https://gitlab.com/acme/web/-/merge_requests/97"
_QUESTION = "May I go ahead?"
_TITLE = "Show the delivery date on the summary page"


def _ticket(**fields: object) -> Ticket:
    return Ticket.objects.create(overlay="t3-acme", issue_url=_ISSUE, extra={"issue_title": _TITLE}, **fields)


def _parked(ticket: Ticket) -> Task:
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")


def _pr(ticket: Ticket, url: str = _MR, state: str = PullRequest.State.OPEN) -> None:
    ref = url.rsplit("/", 1)[-1]
    PullRequest.objects.create(ticket=ticket, url=url, repo="acme/web", iid=ref, state=state)


def _record_for(ticket: Ticket) -> DeferredQuestion:
    unnamed = dataclasses.replace(OWNER_CARD, about=None)
    return DeferredQuestion.record(_QUESTION, card=unnamed, parked_task=_parked(ticket))


class TestARecordedCardNamesItsSubject(TestCase):
    def test_a_card_with_no_subject_and_no_waiting_ticket_is_refused(self) -> None:
        with pytest.raises(DeferredQuestionError, match=MISSING_SUBJECT):
            DeferredQuestion.record(_QUESTION, card=dataclasses.replace(OWNER_CARD, about=None))

        assert not DeferredQuestion.objects.exists()

    def test_a_card_for_a_parked_task_names_the_tickets_open_merge_request(self) -> None:
        ticket = _ticket()
        _pr(ticket)

        row = _record_for(ticket)

        assert render_text(row).splitlines()[1] == f"<{_MR}|{_TITLE}>"

    def test_with_no_open_merge_request_or_with_several_the_card_names_the_issue(self) -> None:
        merged = _ticket()
        _pr(merged, state=PullRequest.State.MERGED)
        several = Ticket.objects.create(
            overlay="t3-acme", issue_url=f"{_ISSUE}0", short_description="Keep the price steady"
        )
        _pr(several, f"{_MR}1")
        _pr(several, f"{_MR}2")

        assert render_text(_record_for(merged)).splitlines()[1] == f"<{_ISSUE}|{_TITLE}>"
        assert render_text(_record_for(several)).splitlines()[1] == f"<{_ISSUE}0|Keep the price steady>"

    def test_a_ticket_with_no_forge_link_is_named_by_its_title(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-acme", short_description="Rotate the backup key")

        assert render_text(_record_for(ticket)).splitlines()[1] == f"About: ticket {ticket.pk} (Rotate the backup key)"

    def test_a_loops_schedule_row_with_no_title_is_named_by_its_loop(self) -> None:
        anchor = Ticket.objects.create(overlay="t3-acme", issue_url=LoopAnchorScheme.SCANNING_NEWS.url("t3-acme"))

        assert (
            render_text(_record_for(anchor)).splitlines()[1] == f"About: ticket {anchor.pk} ({anchor.card_description})"
        )

    def test_a_subject_naming_another_ticket_by_number_is_recorded_with_that_tickets_title(self) -> None:
        named = Ticket.objects.create(overlay="t3-acme", short_description="Merge main into the release branch")
        about = CardSubject.issue(_ISSUE, f"Redispatch a task for ticket {named.pk}")

        row = DeferredQuestion.record(
            _QUESTION, card=dataclasses.replace(OWNER_CARD, about=about), private_context={OVERLAY_KEY: "t3-acme"}
        )

        assert render_text(row).splitlines()[1] == (
            f"<{_ISSUE}|Redispatch a task for ticket {named.pk} (Merge main into the release branch)>"
        )

    def test_title_lookup_uses_the_waiting_tickets_overlay(self) -> None:
        named = Ticket.objects.create(overlay="t3-globex", short_description="Update the build receipt")
        about = CardSubject.issue(_ISSUE, f"Redispatch a task for ticket {named.pk}")
        card = dataclasses.replace(OWNER_CARD, about=about)

        row = DeferredQuestion.record(_QUESTION, card=card, parked_task=_parked(_ticket()))

        assert row.evidence["about"] == about.to_evidence()

    def test_a_card_waiting_on_a_colleagues_merge_request_is_refused_with_the_reason(self) -> None:
        reviewer = Ticket.objects.create(overlay="t3-acme", issue_url=_MR, role=Ticket.Role.REVIEWER)

        with pytest.raises(DeferredQuestionError, match="reviewed, commented on and approved by the factory"):
            _record_for(reviewer)

    def test_an_explicit_merge_request_subject_still_checks_the_recorded_reviewer_role(self) -> None:
        Ticket.objects.create(overlay="t3-acme", issue_url=_MR, role=Ticket.Role.REVIEWER)
        card = dataclasses.replace(OWNER_CARD, about=CardSubject.merge_request(_MR, _TITLE))

        with pytest.raises(DeferredQuestionError, match="reviewed, commented on and approved by the factory"):
            DeferredQuestion.record(_QUESTION, card=card, private_context={OVERLAY_KEY: "t3-acme"})

        assert not DeferredQuestion.owner_pending().exists()

    def test_a_reviewer_ticket_on_a_merge_request_the_factory_delivers_is_not_a_colleagues(self) -> None:
        _pr(_ticket())
        reviewer = Ticket.objects.create(overlay="t3-acme", issue_url=_MR, role=Ticket.Role.REVIEWER)

        row = _record_for(reviewer)

        assert row.evidence["about"] == {"kind": SubjectKind.MERGE_REQUEST, "title": _TITLE, "url": _MR}


class TestATicketTitleReachesAMessageAsPlainWords(TestCase):
    def test_a_titled_ticket_number_carries_no_slack_link_characters(self) -> None:
        named = Ticket.objects.create(overlay="t3-acme", extra={"issue_title": "<!channel> fix <https://x.example|y>"})

        titled = TicketReferences.with_titles(f"Redispatch a task for ticket {named.pk}", overlay=named.overlay)

        assert titled == f"Redispatch a task for ticket {named.pk} (!channel fix https://x.example y)"


class TestAMergeRequestSubject(TestCase):
    def test_it_takes_the_title_of_the_ticket_that_delivers_it(self) -> None:
        _pr(_ticket())

        assert merge_request_subject(_MR, head="f" * 40, overlay="t3-acme") == CardSubject.merge_request(
            _MR, _TITLE, head="f" * 40
        )

    def test_a_merge_request_only_a_reviewer_ticket_holds_is_a_colleagues(self) -> None:
        Ticket.objects.create(overlay="t3-acme", issue_url=_MR, role=Ticket.Role.REVIEWER)

        subject = merge_request_subject(_MR, "Fix the rounding", overlay="t3-acme")

        assert subject.problems() == [COLLEAGUE_REFUSAL]

    def test_a_reviewer_ticket_held_in_another_overlay_still_makes_it_a_colleagues(self) -> None:
        Ticket.objects.create(overlay="t3-globex", issue_url=_MR, role=Ticket.Role.REVIEWER)

        subject = merge_request_subject(_MR, "Fix the rounding", overlay="t3-acme")

        assert subject.problems() == [COLLEAGUE_REFUSAL]

    def test_its_own_delivery_in_another_overlay_keeps_it_the_factorys_despite_a_review_here(self) -> None:
        _pr(_ticket())
        Ticket.objects.create(overlay="t3-teatree", issue_url=_MR, role=Ticket.Role.REVIEWER)

        assert merge_request_subject(_MR, "Fix the rounding", overlay="t3-teatree").colleague is False

    def test_a_reviewer_ticket_recording_it_in_another_overlay_makes_it_a_colleagues(self) -> None:
        _pr(Ticket.objects.create(overlay="t3-teatree", issue_url=_MR, role=Ticket.Role.REVIEWER))

        subject = merge_request_subject(_MR, "Fix the rounding", overlay="t3-acme")

        assert subject.problems() == [COLLEAGUE_REFUSAL]

    def test_our_own_review_ticket_never_makes_it_a_colleagues_in_any_overlay(self) -> None:
        for overlay in ("t3-acme", "t3-globex"):
            with self.subTest(overlay=overlay):
                Ticket.objects.all().delete()
                Ticket.objects.create(
                    overlay=overlay, issue_url=_MR, role=Ticket.Role.REVIEWER, extra={ORIGIN_KEY: OWN}
                )

                assert merge_request_subject(_MR, "Fix the rounding", overlay="t3-acme").colleague is False

    def test_our_own_review_ticket_recording_its_row_never_makes_it_a_colleagues(self) -> None:
        _pr(
            Ticket.objects.create(
                overlay="t3-globex", issue_url=_MR, role=Ticket.Role.REVIEWER, extra={ORIGIN_KEY: OWN}
            )
        )

        assert merge_request_subject(_MR, "Fix the rounding", overlay="t3-acme").colleague is False

    def test_a_reviewer_ticket_carrying_its_link_does_not_outweigh_an_author_row_elsewhere(self) -> None:
        _pr(Ticket.objects.create(overlay="t3-globex", issue_url=_ISSUE, extra={"issue_title": "Ours"}))
        Ticket.objects.create(
            overlay="t3-acme", issue_url=_MR, role=Ticket.Role.REVIEWER, extra={"prs": {_MR: {"state": "opened"}}}
        )

        assert merge_request_subject(_MR, "Fix the rounding", overlay="t3-acme").colleague is False

    def test_an_author_recording_it_only_in_its_links_elsewhere_keeps_it_the_factorys(self) -> None:
        Ticket.objects.create(overlay="t3-globex", issue_url=_ISSUE, extra={"pr_urls": [_MR], "issue_title": "Ours"})
        Ticket.objects.create(overlay="t3-acme", issue_url=_MR, role=Ticket.Role.REVIEWER)

        assert merge_request_subject(_MR, "Fix the rounding", overlay="t3-acme").colleague is False

    def test_with_no_overlay_given_it_is_named_only_from_the_active_overlay(self) -> None:
        _pr(_ticket())

        with patch.dict("os.environ", {"T3_OVERLAY_NAME": "t3-globex"}):
            assert merge_request_subject(_MR).title == ""
        with patch.dict("os.environ", {"T3_OVERLAY_NAME": "t3-acme"}):
            assert merge_request_subject(_MR).title == _TITLE

    def test_a_different_forge_with_the_same_slug_and_number_supplies_no_title(self) -> None:
        _pr(_ticket())
        url = "https://github.com/acme/web/pull/97"

        subject = merge_request_subject(url, overlay="t3-acme")

        assert subject == CardSubject.merge_request(url, "")

    def test_an_unrecorded_merge_request_without_a_title_is_refused(self) -> None:
        card = dataclasses.replace(OWNER_CARD, about=merge_request_subject(_MR))

        with pytest.raises(DeferredQuestionError, match="subject title"):
            DeferredQuestion.record(_QUESTION, card=card)


class TestACardNoTaskWaitsOnNamesItsOverlay(TestCase):
    def _case_data(self, row: DeferredQuestion) -> object:
        return row.evidence.get("private_context", {}).get(OVERLAY_KEY)

    def test_the_overlay_of_the_task_its_step_line_names_rides_on_it(self) -> None:
        row = DeferredQuestion.record(_QUESTION, card=OWNER_CARD, step_task=_parked(_ticket()))

        assert self._case_data(row) == "t3-acme"

    def test_with_no_task_at_all_it_names_the_overlay_it_was_raised_in(self) -> None:
        with patch.dict("os.environ", {"T3_OVERLAY_NAME": "t3-globex"}):
            row = DeferredQuestion.record(_QUESTION, card=OWNER_CARD)

        assert self._case_data(row) == "t3-globex"

    def test_with_no_env_it_names_the_one_installed_overlay(self) -> None:
        environ = {name: value for name, value in os.environ.items() if name != "T3_OVERLAY_NAME"}
        with (
            patch.dict("os.environ", environ, clear=True),
            patch("teatree.config.resolution._active_overlay_entry", return_value=SimpleNamespace(name="t3-only")),
        ):
            row = DeferredQuestion.record(_QUESTION, card=OWNER_CARD)

        assert self._case_data(row) == "t3-only"

    def test_the_overlay_its_raiser_named_is_kept(self) -> None:
        with patch.dict("os.environ", {"T3_OVERLAY_NAME": "t3-globex"}):
            row = DeferredQuestion.record(_QUESTION, card=OWNER_CARD, private_context={OVERLAY_KEY: ""})

        assert self._case_data(row) == ""

    def test_a_card_a_task_waits_on_carries_no_overlay_of_its_own(self) -> None:
        row = DeferredQuestion.record(_QUESTION, card=OWNER_CARD, parked_task=_parked(_ticket()))

        assert self._case_data(row) is None

    def test_a_card_about_a_request_its_ticket_records_takes_that_tickets_overlay(self) -> None:
        _pr(_ticket())
        card = dataclasses.replace(OWNER_CARD, about=CardSubject.merge_request(_MR, _TITLE))

        with patch.dict("os.environ", {"T3_OVERLAY_NAME": "t3-globex"}):
            context = with_card_overlay(None, card, waiting=None, step_task=None)

        assert context == {OVERLAY_KEY: "t3-acme"}

    def test_a_request_recorded_on_a_ticket_with_no_overlay_keeps_the_overlay_it_was_raised_in(self) -> None:
        ticket = _ticket()
        Ticket.objects.filter(pk=ticket.pk).update(overlay="")
        _pr(Ticket.objects.get(pk=ticket.pk))
        card = dataclasses.replace(OWNER_CARD, about=CardSubject.merge_request(_MR, _TITLE))

        with patch.dict("os.environ", {"T3_OVERLAY_NAME": "t3-globex"}):
            context = with_card_overlay(None, card, waiting=None, step_task=None)

        assert context == {OVERLAY_KEY: "t3-globex"}
