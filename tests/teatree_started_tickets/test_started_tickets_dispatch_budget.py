from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.started_tickets import dispatch as dispatch_module
from teatree.started_tickets import sweep as sweep_module
from teatree.started_tickets import verdict as verdict_module
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Context, Verdict
from teatree.utils import run
from teatree.utils.git_network_budget import GIT_NETWORK_CALLS_SETTING, GitNetworkBudget
from tests._scoped_sleep import sleep_recorded
from tests._stranded_fixtures import Slot, stand_no_worker_up, stranded
from tests.teatree_started_tickets.test_started_tickets import _started

_SPENT_TICK = {"T3_LOOPS_TICK_SUBPROCESS": "1", GIT_NETWORK_CALLS_SETTING: "0"}


class TestASelectedTicketCanReadTheRemoteAfterTheClassificationSpentTheBudget(TestCase):
    def test_the_reclassification_under_the_reservation_gets_its_own_reads(self) -> None:
        ticket = _started(431)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None
        seen: list[int | None] = []

        def reads_the_remote(selected: object, _ctx: Context) -> Verdict:
            seen.append(run.git_network_budget.claim("ls-remote", ["ls-remote", "origin"]))
            return verdict

        with (
            patch.dict("os.environ", _SPENT_TICK),
            patch.object(run, "git_network_budget", GitNetworkBudget()),
            patch.object(dispatch_module, "classify_or_skip", side_effect=reads_the_remote),
            patch.object(sweep_module, "_dispatch", return_value="done"),
        ):
            action = sweep_module._act(verdict)

        # The stand-in dispatch changes nothing, so the owed check classifies again under its own allowance.
        assert (action, seen) == ("done", [None, None])

    def test_the_allowance_is_a_bounded_number_of_reads_not_an_open_door(self) -> None:
        ticket = _started(432)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None
        answers: list[int | None] = []

        def reads_until_refused(selected: object, _ctx: Context) -> Verdict:
            answers.extend(
                run.git_network_budget.claim("ls-remote", ["ls-remote", "origin"])
                for _ in range(dispatch_module.DISPATCH_NETWORK_READS + 1)
            )
            return verdict

        with (
            patch.dict("os.environ", _SPENT_TICK),
            patch.object(run, "git_network_budget", GitNetworkBudget()),
            patch.object(dispatch_module, "classify_or_skip", side_effect=reads_until_refused),
            patch.object(sweep_module, "_dispatch", return_value="done"),
        ):
            sweep_module._act(verdict)

        assert answers == ([None] * dispatch_module.DISPATCH_NETWORK_READS + [0]) * 2

    def test_every_selected_ticket_gets_the_full_allowance(self) -> None:
        answers: list[list[int | None]] = []
        verdicts = []
        for number in (434, 435, 436):
            verdict = verdict_module.classify(_started(number), Context.build())
            assert verdict is not None
            verdicts.append(verdict)

        def reads_the_allowance(selected: object, _ctx: Context) -> Verdict:
            answers.append(
                [
                    run.git_network_budget.claim("ls-remote", ["ls-remote", "origin"])
                    for _ in range(dispatch_module.DISPATCH_NETWORK_READS)
                ]
            )
            return verdicts[0]

        with (
            patch.dict("os.environ", _SPENT_TICK),
            patch.object(run, "git_network_budget", GitNetworkBudget()),
            patch.object(dispatch_module, "classify_or_skip", side_effect=reads_the_allowance),
            patch.object(sweep_module, "_dispatch", return_value="done"),
        ):
            for verdict in verdicts:
                sweep_module._act(verdict)

        assert answers == [[None] * dispatch_module.DISPATCH_NETWORK_READS] * 3 * 2

    def test_the_allowance_is_withdrawn_when_the_reclassification_ends(self) -> None:
        ticket = _started(433)
        verdict = verdict_module.classify(ticket, Context.build())
        assert verdict is not None

        with (
            patch.dict("os.environ", _SPENT_TICK),
            patch.object(run, "git_network_budget", GitNetworkBudget()),
            patch.object(dispatch_module, "classify_or_skip", return_value=verdict),
            patch.object(sweep_module, "_dispatch", return_value="done"),
        ):
            sweep_module._act(verdict)
            later_reader = run.git_network_budget.claim("fetch", ["fetch", "origin"])

        assert later_reader == 0


class TestStartedTicketsDispatchBudget:
    @pytest.mark.django_db
    @pytest.mark.parametrize("count", [9, 12, 14])
    def test_stranded_tickets_beyond_what_the_budget_classifies_are_still_pushed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "data"))
        stand_no_worker_up(tmp_path, monkeypatch)
        tickets = []
        for index in range(count):
            root = tmp_path / f"slot-{index}"
            root.mkdir()
            tickets.append(stranded(Slot.build(root), 700 + index, Ticket.State.CODED))
        monkeypatch.setenv("T3_LOOPS_TICK_SUBPROCESS", "1")
        monkeypatch.delenv(GIT_NETWORK_CALLS_SETTING, raising=False)
        monkeypatch.setattr(run, "git_network_budget", GitNetworkBudget())

        with sleep_recorded():
            outcomes = [outcome for outcome in sweep() if outcome.ticket in {ticket.pk for ticket in tickets}]

        assert [outcome.action.startswith("queued the push") for outcome in outcomes] == [True] * count
