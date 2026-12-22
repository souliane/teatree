"""A deferral is one obligation on the work ledger: what, why, when or on what check, who works it, and on which ticket."""

import datetime as dt
import json
from dataclasses import replace

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.core.models import ConfigSetting, Ticket
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_values import Obligation
from teatree.ops.models.owner_ask_vocabulary import AskOrigin, AskSource, AskState
from teatree.owner_asks.obligations import ObligationRefusedError, is_open_obligation, raise_obligation
from teatree.owner_asks.owner_ask_pointer import digest, short_digest
from teatree.owner_asks.owner_ask_settings import TICK_CAP, tick_cap
from teatree.seam_default.registry import factory_registry_entry
from tests._owner_ask_kit import (
    ONE_CHANGELOG_REQUEST,
    OwnerWithTheLoopOnTestCase,
    advance_to,
    asks,
    core_agrees_on_the_owner,
    owner_says,
)

WEEK_WATCH = "Watch the default branch CI for a week after the disk guard change."
WEEK_WATCH_WHY = "The change was merged on 18 Nov and a red main would hide behind a green merge request."
DUE = dt.date(2026, 11, 25)


def _watch(**changes: object) -> OwnerAsk:
    watch = Obligation(
        origin=AskOrigin.PEER,
        requester="coordinator",
        key="peer:t3-teatree:week-watch",
        what=WEEK_WATCH,
        why=WEEK_WATCH_WHY,
        due=DUE,
        condition="default_branch_green",
        condition_args={"repo": "/srv/example-factory"},
        role="coordinator",
    )
    return raise_obligation(replace(watch, **changes))


class TestARaisedDeferralKeepsEverythingTheTickNeeds(OwnerWithTheLoopOnTestCase):
    def test_it_stores_what_why_due_day_check_role_and_host_ticket(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.com/example-group/tooling/example-factory/-/issues/12")

        ask = _watch(ticket=ticket)

        assert (ask.origin, ask.source, ask.origin_key, ask.ticket_id) == (
            AskOrigin.PEER,
            AskSource.OBLIGATION,
            "peer:t3-teatree:week-watch",
            ticket.pk,
        )
        assert ask.in_force_version().text == WEEK_WATCH
        assert (ask.why_summary, ask.role) == (WEEK_WATCH_WHY, "coordinator")
        assert ask.due_at == dt.datetime(2026, 11, 25, tzinfo=dt.UTC)
        assert (ask.condition, ask.condition_args) == ("default_branch_green", {"repo": "/srv/example-factory"})

    def test_raising_the_same_key_again_returns_the_one_row(self) -> None:
        first, again = _watch(), _watch(what="Another way to say it.")

        assert again.pk == first.pk
        assert OwnerAsk.objects.count() == 1

    def test_a_date_alone_is_a_reminder_with_no_check(self) -> None:
        ask = _watch(condition="", condition_args={})

        assert (ask.condition, ask.due_at) == ("", dt.datetime(2026, 11, 25, tzinfo=dt.UTC))


class TestADeferralThatCannotBeCheckedIsRefused(OwnerWithTheLoopOnTestCase):
    def test_each_refusal_names_the_cause_and_stores_nothing(self) -> None:
        refusals: list[tuple[dict[str, object], str]] = [
            ({"condition": "deploy_is_nice"}, "no condition named 'deploy_is_nice'"),
            ({"condition_args": {}}, "default_branch_green needs repo"),
            ({"due": None}, "a condition is checked on a day"),
            ({"why": ""}, "a deferral needs its why"),
            ({"why": "x" * 281}, "at most 280"),
            ({"role": "Not A Role"}, "role"),
            ({"origin": AskOrigin.OWNER}, "raises no obligation"),
        ]
        for changes, named in refusals:
            with self.subTest(changes=changes), pytest.raises(ObligationRefusedError, match=named):
                _watch(**changes)

        assert OwnerAsk.objects.count() == 0

    def test_words_that_reproduce_the_owners_own_are_refused(self) -> None:
        owner_says(ONE_CHANGELOG_REQUEST)

        with pytest.raises(ObligationRefusedError, match="reproduce the owner's own words"):
            _watch(what=ONE_CHANGELOG_REQUEST)

        assert OwnerAsk.objects.count() == 0


class TestAnObligationThatIsNoDeferralKeepsNoCopyOfTheOwnersWords(OwnerWithTheLoopOnTestCase):
    def test_what_or_why_that_reproduces_the_owners_own_is_refused_and_stores_nothing(self) -> None:
        owner_says(ONE_CHANGELOG_REQUEST)
        own_words = "Rebase the stale review branch onto main."
        for field, what, why in (("what", ONE_CHANGELOG_REQUEST, ""), ("why", own_words, ONE_CHANGELOG_REQUEST)):
            with (
                self.subTest(field=field),
                pytest.raises(ObligationRefusedError, match="reproduce the owner's own words"),
            ):
                raise_obligation(
                    Obligation(
                        origin=AskOrigin.PEER, requester="task:7", key=f"peer:open-item:{field}", what=what, why=why
                    )
                )

        assert OwnerAsk.objects.count() == 0


class TestADeferralRaisedAgainAfterItClosed(OwnerWithTheLoopOnTestCase):
    def _raise(self, what: str, due: str) -> tuple[int, str]:
        return asks("raise", what, "--why", WEEK_WATCH_WHY, "--due", due)

    def test_a_closed_deferral_is_followed_by_a_fresh_open_one_that_the_tick_reads(self) -> None:
        for closed_as in (AskState.ACKNOWLEDGED, AskState.WITHDRAWN):
            with self.subTest(closed_as=closed_as), core_agrees_on_the_owner():
                what = f"{WEEK_WATCH} Closed as {closed_as}."
                self._raise(what, "2026-11-25")
                first = OwnerAsk.objects.get(origin_key__endswith=short_digest(digest(what)))
                advance_to(first, closed_as)

                code, out = self._raise(what, "2026-12-02")

                second = OwnerAsk.objects.get(origin_key=f"{first.origin_key}:after:{first.pk}")
                assert (code, out.strip()) == (0, f"ask:{second.pk}")
                assert (second.state, second.due_at) == (AskState.ASKED, dt.datetime(2026, 12, 2, tzinfo=dt.UTC))
                assert is_open_obligation(second.pk)
                assert not is_open_obligation(first.pk)

    def test_raising_an_open_deferral_again_still_returns_the_one_row(self) -> None:
        self._raise(WEEK_WATCH, "2026-11-25")
        [first] = OwnerAsk.objects.all()

        code, out = self._raise(WEEK_WATCH, "2026-12-02")

        assert (code, out.strip()) == (0, f"ask:{first.pk}")
        assert OwnerAsk.objects.count() == 1


class TestTheSessionCommandRaisesIt(OwnerWithTheLoopOnTestCase):
    def _raise(self, *extra: str) -> tuple[int, str]:
        return asks(
            "raise",
            WEEK_WATCH,
            "--why",
            WEEK_WATCH_WHY,
            "--due",
            "2026-11-25",
            *extra,
        )

    def test_it_files_the_obligation_under_the_qualified_key_and_prints_its_id(self) -> None:
        code, out = self._raise("--check", "default_branch_green repo=/srv/example-factory")

        ask = OwnerAsk.objects.get()
        assert (code, out.strip()) == (0, f"ask:{ask.pk}")
        assert (ask.origin, ask.origin_key, ask.condition_args) == (
            AskOrigin.PEER,
            f"peer:t3-teatree:session:{short_digest(digest(WEEK_WATCH))}",
            {"repo": "/srv/example-factory"},
        )

    def test_the_role_that_works_it_and_its_host_ticket_are_carried_onto_the_row(self) -> None:
        host = Ticket.objects.create(issue_url="https://example.invalid/host/-/issues/3", overlay="t3-teatree")

        code, out = self._raise("--worker", f"devops@{host.pk}")

        ask = OwnerAsk.objects.get()
        assert (code, out.strip()) == (0, f"ask:{ask.pk}")
        assert (ask.role, ask.ticket_id) == ("devops", host.pk)

    def test_a_session_deferral_without_a_worker_keeps_the_default_role_and_no_ticket(self) -> None:
        self._raise()

        ask = OwnerAsk.objects.get()
        assert (ask.role, ask.ticket_id) == ("coordinator", None)

    def test_the_same_words_on_another_host_ticket_are_a_row_of_their_own(self) -> None:
        first, second = (
            Ticket.objects.create(issue_url=f"https://example.invalid/host/-/issues/{number}", overlay="t3-teatree")
            for number in (3, 4)
        )

        self._raise("--worker", f"@{first.pk}")
        self._raise("--worker", f"@{second.pk}")

        assert sorted(OwnerAsk.objects.values_list("ticket_id", flat=True)) == sorted([first.pk, second.pk])

    def test_a_ticket_that_does_not_exist_is_refused_and_files_nothing(self) -> None:
        with pytest.raises(CommandError, match="no ticket 9999"):
            self._raise("--worker", "@9999")

        assert OwnerAsk.objects.count() == 0

    def test_a_worker_that_is_no_role_at_ticket_is_refused_and_files_nothing(self) -> None:
        with pytest.raises(CommandError, match="--worker is <role>@<ticket pk>"):
            self._raise("--worker", "devops@twelve")

        assert OwnerAsk.objects.count() == 0

    def test_a_check_argument_that_is_no_name_value_pair_is_refused_and_files_nothing(self) -> None:
        with pytest.raises(CommandError, match="name=value"):
            self._raise("--check", "default_branch_green /srv/example-factory")

        assert OwnerAsk.objects.count() == 0

    def test_an_unregistered_condition_is_refused_with_the_registered_names(self) -> None:
        with pytest.raises(CommandError, match="registered ones are"):
            self._raise("--check", "deploy_is_nice")

        assert OwnerAsk.objects.count() == 0

    def test_a_deferral_with_neither_a_day_nor_a_check_is_refused(self) -> None:
        with pytest.raises(CommandError, match="a due day or a condition"):
            asks("raise", WEEK_WATCH, "--why", WEEK_WATCH_WHY)

    def test_status_counts_open_and_overdue_deferrals(self) -> None:
        self._raise()

        document = json.loads(asks("status", "--json")[1])

        assert (document["obligations"]["open"], document["obligations"]["overdue"]) == (1, 1)


class TestFullStatusShowsTheObligationCounts(OwnerWithTheLoopOnTestCase):
    def test_the_followup_refresh_that_full_status_runs_carries_open_and_overdue(self) -> None:
        _watch()
        _watch(key="peer:t3-teatree:later-watch", due=dt.date(2999, 1, 1))

        counts = call_command("followup", "refresh")

        assert (counts["obligations_open"], counts["obligations_overdue"]) == (2, 1)

    def test_a_ledger_without_obligations_shows_zero_not_nothing(self) -> None:
        counts = call_command("followup", "refresh")

        assert (counts["obligations_open"], counts["obligations_overdue"]) == (0, 0)


class TestThePlannedPerTickDefaultKeepsConfiguredCaps(OwnerWithTheLoopOnTestCase):
    def test_the_default_is_five_and_an_explicit_cap_still_takes_effect(self) -> None:
        assert tick_cap() == 5
        entry = dict(factory_registry_entry(TICK_CAP))
        entry[TICK_CAP] = 11
        ConfigSetting.objects.set_value("overlays", {"t3-teatree": entry})
        assert tick_cap() == 11
