"""``t3 <overlay> retro finding`` — the lane retro persists a lesson WITH.

A finding is recorded in the consolidation ledger and queued on the umbrella host's
pending ledger for the backlog sweep — the drain dreaming Pass 2 already uses.
"""

import json
from contextlib import redirect_stderr
from io import StringIO
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.cli.django_groups import DJANGO_GROUPS
from teatree.config.settings import UserSettings
from teatree.core.management.commands.retro import Command as RetroCommand
from teatree.core.models import ConsolidatedMemory, Task, Ticket

_UMBRELLA = "https://gitlab.com/o/factory/-/work_items/249"
_RULE = "Run the tree-wide health gate before any push."
_CITATION = "pushed without running the gate, CI went red"
_DESTINATION = "skills/ship/SKILL.md"


class _RunsTheFindingCommand(TestCase):
    def setUp(self) -> None:
        self.enterContext(
            patch(
                "teatree.core.models.dream_gap_ledger.get_effective_settings",
                return_value=UserSettings(dream_umbrella_url=_UMBRELLA),
            )
        )

    def _run(self, **kwargs: object) -> dict[str, object]:
        options: dict[str, object] = {"rule": _RULE, "citation": _CITATION, "destination": _DESTINATION, **kwargs}
        output = call_command("retro", "finding", stdout=StringIO(), **options)
        return cast("dict[str, object]", json.loads(output))

    @staticmethod
    def _pending() -> list[dict[str, str]]:
        return Ticket.objects.get(issue_url=_UMBRELLA).extra.get("dream_gap_pending", [])


class RetroFindingCommandTest(_RunsTheFindingCommand):
    def setUp(self) -> None:
        super().setUp()
        Ticket.objects.create(issue_url=_UMBRELLA)

    def test_a_finding_is_queued_for_the_sweep_and_schedules_nothing(self) -> None:
        result = self._run()
        assert (result["queued"], result["withheld"], result["umbrella_url"]) == (True, False, _UMBRELLA)
        assert [entry["gap_key"] for entry in self._pending()] == [result["cluster_key"]]
        assert Task.objects.count() == 0
        assert ConsolidatedMemory.objects.get(cluster_key=result["cluster_key"]).verified_citation == _CITATION

    def test_a_re_run_queues_nothing_twice(self) -> None:
        first = self._run()
        second = self._run()
        assert second["cluster_key"] == first["cluster_key"]
        assert second["queued"] is False
        assert len(self._pending()) == 1

    def test_a_dry_run_records_no_row_and_queues_nothing(self) -> None:
        result = self._run(dry_run=True)
        assert result["queued"] is False
        assert ConsolidatedMemory.objects.count() == 0
        assert self._pending() == []

    def test_a_bare_reference_in_the_rule_is_withheld_and_nothing_is_queued(self) -> None:
        with patch("teatree.loops.dream.umbrella_ledger.find_bare_references", return_value=["#4242"]):
            result = self._run(rule="Never name #4242 in a public commit.")
        assert result["withheld"] is True
        assert self._pending() == []

    def test_a_missing_rule_is_a_refusal_not_a_silent_pass(self) -> None:
        result = self._run(rule="  ")
        assert "rule" in str(result["error"])
        assert ConsolidatedMemory.objects.count() == 0


class RetroFindingRefusalTest(_RunsTheFindingCommand):
    def test_a_destination_outside_a_teatree_fix_path_is_a_refusal(self) -> None:
        result = self._run(destination="~/notes/lessons.md")
        assert "destination" in str(result["error"])
        assert ConsolidatedMemory.objects.count() == 0

    def test_a_dry_run_refuses_that_destination_too(self) -> None:
        result = self._run(destination="~/notes/lessons.md", dry_run=True)
        assert "destination" in str(result["error"])


class RetroFindingWithoutAnUmbrellaTicketTest(_RunsTheFindingCommand):
    def test_the_finding_makes_the_umbrella_row_and_is_queued_on_it(self) -> None:
        result = self._run()
        assert "error" not in result
        assert result["queued"] is True
        assert [entry["gap_key"] for entry in self._pending()] == [result["cluster_key"]]
        assert Ticket.objects.get(issue_url=_UMBRELLA).state == Ticket.State.IGNORED
        assert list(ConsolidatedMemory.objects.needs_ticket()) == []


class RetroFindingWithoutAnUmbrellaUrlTest(_RunsTheFindingCommand):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            patch(
                "teatree.core.models.dream_gap_ledger.get_effective_settings",
                return_value=UserSettings(dream_umbrella_url=""),
            )
        )

    def test_the_finding_is_recorded_and_stays_in_the_drain_queue(self) -> None:
        result = self._run()
        assert "error" not in result
        assert result["queued"] is False
        assert "dream_umbrella_url is blank" in str(result["reason"])
        row = ConsolidatedMemory.objects.get(cluster_key=result["cluster_key"])
        assert list(ConsolidatedMemory.objects.needs_ticket()) == [row]
        assert Ticket.objects.count() == 0


class RetroVerbSurfaceTest(TestCase):
    def test_the_group_lists_exactly_the_leaves_the_command_registers(self) -> None:
        registered = {
            (item.name or (item.callback.__name__ if item.callback else "")).replace("_", "-")
            for item in RetroCommand.typer_app.registered_commands
            if item.name or item.callback
        }
        assert {name for name, _ in DJANGO_GROUPS["retro"].subcommands} == registered == {"finding", "gate-failures"}

    def test_escalate_is_an_unknown_option_of_gate_failures(self) -> None:
        err = StringIO()
        argv = ["manage.py", "retro", "gate-failures", "--escalate"]
        with redirect_stderr(err), pytest.raises(SystemExit) as exc:
            RetroCommand(stdout=StringIO(), stderr=err).run_from_argv(argv)
        assert exc.value.code != 0
        assert "No such option '--escalate'" in err.getvalue()
