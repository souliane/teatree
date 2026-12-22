"""A merged merge request and a finished ticket each get their card once, stored and announced once."""

import datetime as dt
import json
from io import StringIO
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing, Mode, ModeOverride, PullRequest, Ticket
from teatree.core.owner_dm import admin_post_contract
from teatree.core.owner_dm.admin_post_contract import AdminMessage
from teatree.loop.domain_jobs import jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.scorecard.badges import mr_badges
from teatree.scorecard.constants import MR_KEY, TICKET_KEY
from teatree.scorecard.mr_card import MrFacts
from teatree.scorecard.scanner import ScorecardScanner
from teatree.seam_default.overlay import DefaultOverlay
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._scorecard_kit import OVERLAY, at, move, task, ticket

_URL = "https://gitlab.com/example-group/example-product/-/merge_requests/98"
_MERGED_AT = at(30)


def _soon() -> dt.datetime:
    return _MERGED_AT + dt.timedelta(hours=1)


def _long_after() -> dt.datetime:
    return _MERGED_AT + dt.timedelta(days=3)


class _Forge:
    """Stands in for the forge reads; counts how many times the card builder went to the forge."""

    def __init__(self, title: str = "") -> None:
        self.reads = 0
        self.title = title

    def __call__(self, url: str, *, ours: object, review_requested_at: dt.datetime | None) -> MrFacts:
        self.reads += 1
        _ = (ours, review_requested_at)
        return MrFacts(
            url=url,
            title=self.title,
            merged_at=_MERGED_AT,
            version_times=(at(20), at(26)),
            review_requested_at=at(21),
            first_reviewer_action_at=at(25),
        )


def _merged_ticket(number: int = 654, url: str = _URL) -> Ticket:
    row = ticket(number, state=Ticket.State.MERGED)
    move(row, "not_started", "work_started", at(0))
    move(row, "work_started", "pr_opened", at(20))
    move(row, "pr_opened", "merged", _MERGED_AT)
    task(row, "coding", created=at(0), admitted=at(1))
    PullRequest.objects.create(ticket=row, url=url, state=PullRequest.State.MERGED)
    return row


def _pings() -> list[str]:
    return sorted(
        BotPing.objects.filter(idempotency_key__startswith="scorecard:").values_list("idempotency_key", flat=True)
    )


_PULL = "https://github.com/acme/shop/pull/12"


def _github_pull() -> FakeGitHub:
    fake = FakeGitHub()
    pull = {"title": "Show the total", "merged": True, "created_at": _stamp(20), "merged_at": _stamp(30)}
    person, robot = {"login": "robin", "type": "User"}, {"login": "checks[bot]", "type": "Bot"}
    fake.answer("GET", "/repos/acme/shop/pulls/12", pull)
    page = "?per_page=100"
    commits = [{"commit": {"committer": {"date": _stamp(hour)}}} for hour in (19, 26)]
    fake.answer("GET", f"/repos/acme/shop/pulls/12/commits{page}", commits)
    fake.answer("GET", f"/repos/acme/shop/pulls/12/reviews{page}", [{"user": person, "submitted_at": _stamp(25)}])
    fake.answer("GET", f"/repos/acme/shop/pulls/12/comments{page}", [{"user": person, "created_at": _stamp(27)}])
    fake.answer("GET", f"/repos/acme/shop/issues/12/comments{page}", [{"user": robot, "created_at": _stamp(21)}])
    return fake


def _stamp(hours: float) -> str:
    return at(hours).isoformat().replace("+00:00", "Z")


@pytest.mark.django_db
class TestAGitHubPullRequestIsCarded(TestCase):
    def test_both_cards_are_built_from_what_github_records(self) -> None:
        row = _merged_ticket(655, url=_PULL)
        PullRequest.objects.update(review_requested_at=at(21))
        token = patch("teatree.forge_client.github_pull_request.read_token", return_value=TOKEN)

        with _github_pull().serving(), token:
            signals = ScorecardScanner(OVERLAY, clock=_soon).scan()

        assert signals == []
        row.refresh_from_db()
        card = row.extra[MR_KEY][_PULL]
        assert card["push_to_merge_hours"] == pytest.approx(10.0)
        assert card["review_wait"] == [at(21).isoformat(), at(25).isoformat()]
        assert card["version_times"] == [at(20).isoformat(), at(26).isoformat()]
        assert card["head_moves_after_review"] == 1
        assert card["line"].startswith("Scorecard MR shop#12: push to merge 10.0 h ")
        assert row.extra[TICKET_KEY]["number"] == row.ticket_number
        assert _pings() == ["scorecard:mr:acme/shop!12", f"scorecard:ticket:{row.pk}"]


@pytest.mark.django_db
class TestACardIsComputedOnceWhenItMerged(TestCase):
    def test_a_preset_holding_colleague_actions_still_records_both_cards_and_notifies_only_admins(self) -> None:
        row = _merged_ticket()
        forge = _Forge()

        mode = Mode.objects.create(name="scorecard-test", allowed_actions=[])
        ModeOverride.objects.set_override(mode.name, reason="hold colleague actions")
        backend = OverlayBackends(
            name=OVERLAY,
            hosts=(Mock(spec=CodeHostBackend),),
            messaging=Mock(spec=MessagingBackend),
            overlay=DefaultOverlay(),
        )
        jobs = jobs_for_domain(Domain.FOLLOWUP, backend, all_backends=(backend,))
        assert "review_nag" not in {job.scanner.name for job in jobs}
        [scorecard] = [job.scanner for job in jobs if isinstance(job.scanner, ScorecardScanner)]
        scorecard.clock, scorecard.read = _soon, forge
        scorecard.scan()

        row.refresh_from_db()
        assert forge.reads == 1
        assert _URL in row.extra[MR_KEY]
        assert row.extra[TICKET_KEY]["number"] == row.ticket_number
        assert _pings() == ["scorecard:mr:example-group/example-product!98", f"scorecard:ticket:{row.pk}"]
        pings = BotPing.objects.filter(idempotency_key__startswith="scorecard:")
        assert set(pings.values_list("audience", flat=True)) == {NotifyAudience.ADMIN_DELIVERY}
        assert not pings.filter(status=BotPing.Status.PULLED)

    def test_a_second_scan_stores_nothing_new_and_does_not_go_to_the_forge_again(self) -> None:
        _merged_ticket()
        forge = _Forge()
        scanner = ScorecardScanner(overlay_name=OVERLAY, read=forge, clock=_soon)
        scanner.scan()
        reads, pings = forge.reads, _pings()

        scanner.scan()

        assert forge.reads == reads == 1
        assert _pings() == pings
        assert BotPing.objects.filter(idempotency_key__startswith="scorecard:").count() == 2

    def test_a_forge_that_cannot_be_read_stores_nothing_and_tries_again_next_tick(self) -> None:
        row = _merged_ticket()

        def unreadable(url: str, *, ours: object, review_requested_at: object) -> MrFacts:
            msg = "forge down"
            raise ValueError(msg)

        signals = ScorecardScanner(overlay_name=OVERLAY, read=unreadable, clock=_soon).scan()

        row.refresh_from_db()
        assert [signal.kind for signal in signals] == ["scorecard_unreadable"]
        assert MR_KEY not in row.extra
        assert _pings() == []

    def test_a_merge_older_than_a_day_gets_no_card_and_sends_no_line(self) -> None:
        row = _merged_ticket()
        forge = _Forge()

        ScorecardScanner(overlay_name=OVERLAY, read=forge, clock=_long_after).scan()

        row.refresh_from_db()
        assert forge.reads == 0
        assert MR_KEY not in row.extra
        assert TICKET_KEY not in row.extra
        assert _pings() == []

    def test_an_open_pull_request_keeps_the_ticket_card_back(self) -> None:
        row = _merged_ticket()
        PullRequest.objects.create(ticket=row, url=_URL + "0", state=PullRequest.State.OPEN)

        ScorecardScanner(overlay_name=OVERLAY, read=_Forge(), clock=_soon).scan()

        row.refresh_from_db()
        assert _URL in row.extra[MR_KEY]
        assert TICKET_KEY not in row.extra


@pytest.mark.django_db
class TestTheCommandReadsTheStoredCard(TestCase):
    def test_show_prints_the_stored_line_and_the_stored_data_exactly(self) -> None:
        row = _merged_ticket()
        ScorecardScanner(overlay_name=OVERLAY, read=_Forge(), clock=_soon).scan()
        row.refresh_from_db()

        text, raw = StringIO(), StringIO()
        call_command("scorecard", "show", "--ticket", str(row.pk), stdout=text)
        call_command("scorecard", "show", "--ticket", str(row.pk), "--json", stdout=raw)
        mr = StringIO()
        call_command("scorecard", "show", "--mr", _URL, "--json", stdout=mr)

        assert f"ticket {row.ticket_number}" in text.getvalue()
        assert raw.getvalue().strip() == json.dumps(row.extra[TICKET_KEY], indent=2, sort_keys=True)
        assert json.loads(mr.getvalue())["url"] == _URL

    def test_a_card_that_was_never_computed_is_an_error_not_an_empty_answer(self) -> None:
        row = ticket(900)

        with pytest.raises(CommandError, match="no scorecard is stored"):
            call_command("scorecard", "show", "--ticket", str(row.pk))
        with pytest.raises(CommandError, match="no scorecard is stored"):
            call_command("scorecard", "show", "--mr", _URL)


_OLD_CARD = {
    "schema": 1,
    "line": "Scorecard MR example-product!98: push to merge 2.5 h (...)",
    "url": _URL,
    "ticket_id": 1,
    "push_to_merge_hours": 2.5,
    "hours": {
        "factory": 1.7,
        "own_infra": 0.0,
        "external_owner": 0.0,
        "external_review": 0.0,
        "external_outage": 0.0,
        "unclassified": 0.9,
    },
    "ci_red_heads": 1,
    "rework_rounds": 0,
    "head_moves_after_review": 0,
    "cleared_to_merged_hours": None,
    "keystone_human_touches": 0,
    "chain_by_hand": [],
}


@pytest.mark.django_db
class TestCardsStoredBeforeBadgesExistedGetThemFromTheirOwnFields(TestCase):
    def _scan(self) -> _Forge:
        forge = _Forge()
        ScorecardScanner(overlay_name=OVERLAY, read=forge, clock=_soon).scan()
        return forge

    def test_an_old_card_gets_its_badges_and_keeps_every_other_field(self) -> None:
        row = ticket(655, state=Ticket.State.MERGED)
        row.merge_extra(set_keys={MR_KEY: {_URL: _OLD_CARD}})

        forge = self._scan()

        row.refresh_from_db()
        stored = row.extra[MR_KEY][_URL]
        assert stored["badges"] == mr_badges(_OLD_CARD)
        assert {key: value for key, value in stored.items() if key != "badges"} == _OLD_CARD
        assert forge.reads == 0
        assert not _pings()

    def test_a_card_that_has_badges_is_left_alone(self) -> None:
        row = ticket(656, state=Ticket.State.MERGED)
        kept = {**_OLD_CARD, "badges": [[{"label": "kept", "value": "1", "tone": "neutral"}]]}
        row.merge_extra(set_keys={MR_KEY: {_URL: kept}})

        self._scan()

        row.refresh_from_db()
        assert row.extra[MR_KEY][_URL] == kept

    def test_a_card_without_the_fields_the_badges_come_from_is_left_alone(self) -> None:
        row = ticket(657, state=Ticket.State.MERGED)
        row.merge_extra(set_keys={MR_KEY: {_URL: {"line": "a line another writer stored"}}})

        self._scan()

        row.refresh_from_db()
        assert row.extra[MR_KEY][_URL] == {"line": "a line another writer stored"}


@pytest.mark.django_db
class TestTheAnnouncementNamesItsSubjectInOneLine(TestCase):
    def test_both_lines_link_their_subject_say_what_happened_and_pass_the_admin_post_contract(self) -> None:
        row = _merged_ticket()
        Ticket.objects.filter(pk=row.pk).update(short_description="Show the delivery date on the summary")

        ScorecardScanner(overlay_name=OVERLAY, read=_Forge(), clock=_soon).scan()

        texts = list(BotPing.objects.filter(idempotency_key__startswith="scorecard:").values_list("text", flat=True))
        assert len(texts) == 2
        for text in texts:
            assert "Show the delivery date on the summary>" in text
            assert text.endswith("Nothing needed.")
            assert admin_post_contract.problems(AdminMessage(channel="C0ADMIN", text=text)) == []
        assert any(f"<{_URL}|" in text for text in texts)
        assert any(f"<{row.issue_url}|" in text for text in texts)


def _sent_lines(forge: _Forge) -> list[str]:
    ScorecardScanner(overlay_name=OVERLAY, read=forge, clock=_soon).scan()
    texts = list(BotPing.objects.filter(idempotency_key__startswith="scorecard:").values_list("text", flat=True))
    assert len(texts) == 2
    for text in texts:
        assert "no readable title" not in text
        assert admin_post_contract.problems(AdminMessage(channel="C0ADMIN", text=text)) == []
    return texts


@pytest.mark.django_db
class TestALineNamesItsSubjectByTheBestNameRecorded(TestCase):
    def test_a_ticket_with_no_description_is_named_by_its_recorded_merge_request_title(self) -> None:
        row = _merged_ticket()
        recorded = {
            "url": _URL,
            "title": "feat(widget-sections): serve the list of widget colours "
            "(https://gitlab.com/example-group/example-product/-/work_items/77)",
        }
        Ticket.objects.filter(pk=row.pk).update(issue_url=_URL, short_description="", extra={"prs": {_URL: recorded}})

        texts = _sent_lines(_Forge())

        named = f"<{_URL}|feat(widget-sections): serve the list of widget colours>"
        assert all(text.startswith(named) for text in texts), texts
        assert any(" is done, " in text for text in texts)

    def test_with_nothing_recorded_the_title_the_forge_read_names_both_lines(self) -> None:
        row = _merged_ticket()
        Ticket.objects.filter(pk=row.pk).update(short_description="")

        texts = _sent_lines(_Forge(title="Show the delivery date in the cart"))

        assert all("|Show the delivery date in the cart>" in text for text in texts), texts
        row.refresh_from_db()
        assert row.extra[MR_KEY][_URL]["title"] == "Show the delivery date in the cart"

    def test_another_recorded_merge_request_never_lends_its_title_to_this_one(self) -> None:
        row = _merged_ticket()
        other = "https://gitlab.com/example-group/example-product/-/merge_requests/8001"
        Ticket.objects.filter(pk=row.pk).update(short_description="", extra={"prs": {other: {"title": "Count"}}})

        texts = _sent_lines(_Forge(title="Show the delivery date in the cart"))

        assert all("|Show the delivery date in the cart>" in text for text in texts), texts

    def test_with_no_title_anywhere_the_line_names_the_merge_request_and_its_repository(self) -> None:
        row = _merged_ticket()
        Ticket.objects.filter(pk=row.pk).update(issue_url=_URL, short_description="")

        texts = _sent_lines(_Forge())

        assert all(text.startswith(f"<{_URL}|merge request 98 of example-product>") for text in texts), texts
        numbered = texts[0].replace("merge request 98", "merge request !98")
        assert admin_post_contract.problems(AdminMessage(channel="C0ADMIN", text=numbered)) != []
