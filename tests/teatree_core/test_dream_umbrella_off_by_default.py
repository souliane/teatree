"""The dream pass is off until a deployment names an umbrella issue; a blank URL selects no ticket."""

import tomllib
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

import teatree.config
from teatree.config.settings import UserSettings
from teatree.core.factory.dream_staleness import daily_funnel
from teatree.core.models import Ticket
from teatree.core.models.dream_gap_ledger import (
    BATCH_KEY,
    PENDING_KEY,
    RELEASED_KEY,
    DreamGapLedgerError,
    return_gap,
    return_member_gaps,
    umbrella_ticket,
)
from teatree.loops.dream.batch_promote import PromotionBatch
from teatree.loops.dream.funnel import record_funnel

OVERLAY = "t3-teatree"
BLANK_UMBRELLA = "teatree.core.models.dream_gap_ledger.dream_umbrella_url"
DEFAULTS_TOML = Path(teatree.config.__file__).parent / "defaults.toml"
FUNNEL_ENTRY = {
    "at": "2026-11-10T00:00:00+00:00",
    "rows": 1,
    "kept": 1,
    "core_gaps": 1,
    "withheld": 0,
    "pending": 1,
    "folded": 0,
    "addressed": 0,
    "rejected": 0,
    "retired": 0,
    "stranded_hosts": 0,
    "orphans": 0,
}


def _strings(node: object) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def _ticket_without_issue_url(**extra: object) -> Ticket:
    return Ticket.objects.create(overlay=OVERLAY, issue_url="", extra=extra)


class TestTheShippedDefaults:
    def test_no_default_names_the_retired_repository(self) -> None:
        shipped = [*_strings(tomllib.loads(DEFAULTS_TOML.read_text())), *_strings(asdict(UserSettings()))]

        assert [value for value in shipped if "souliane" in value] == []

    def test_the_dream_umbrella_names_no_issue(self) -> None:
        assert UserSettings().dream_umbrella_url == ""


class TestABlankUmbrellaSelectsNoTicket(TestCase):
    def test_the_lookup_finds_nothing_though_a_ticket_has_no_issue_url(self) -> None:
        _ticket_without_issue_url()

        assert umbrella_ticket("") is None

    def test_returning_a_gap_refuses_instead_of_borrowing_such_a_ticket(self) -> None:
        host = Ticket.objects.create(
            overlay=OVERLAY,
            issue_url="https://gitlab.com/o/f/-/work_items/1",
            extra={BATCH_KEY: [{"gap_key": "g", "cluster_key": "g"}]},
        )
        _ticket_without_issue_url()

        with patch(BLANK_UMBRELLA, return_value=""), pytest.raises(DreamGapLedgerError, match="umbrella ticket"):
            return_gap(host, "g", "declined")

    def test_a_released_member_is_not_matched_against_such_a_ticket(self) -> None:
        member = Ticket.objects.create(
            overlay=OVERLAY,
            issue_url="https://gitlab.com/o/f/-/work_items/2",
            state=Ticket.State.IGNORED,
            extra={RELEASED_KEY: {"batch": [{"gap_key": "g"}]}},
        )
        _ticket_without_issue_url(**{PENDING_KEY: [{"gap_key": "g"}]})

        with patch(BLANK_UMBRELLA, return_value=""), pytest.raises(DreamGapLedgerError, match="release stamp"):
            return_member_gaps(member)

    def test_the_funnel_neither_reads_nor_writes_such_a_ticket(self) -> None:
        blank = _ticket_without_issue_url(dream_funnel=[FUNNEL_ENTRY])

        assert daily_funnel("") == []
        with pytest.raises(ValueError, match="no dream umbrella ticket"):
            record_funnel(umbrella_url="", batch=PromotionBatch())
        blank.refresh_from_db()
        assert blank.extra == {"dream_funnel": [FUNNEL_ENTRY]}
