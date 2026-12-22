"""A fallback the work ledger replaces stays in place and visible until the owner's decision and its evidence are recorded."""

from unittest.mock import patch

from django.test import TestCase

from teatree.owner_asks import retirements
from teatree.owner_asks.retirements import Retirement
from tests._owner_ask_kit import asks, status_json

GONE = "teatree.core.module_that_was_removed"
GONE_WITH_ITS_PACKAGE = "package_that_was_removed.module"


def removed(module: str, *, decision: str = "", evidence: str = "") -> tuple[Retirement, ...]:
    return (Retirement("old carrier", (module,), "its parity proof", decision=decision, evidence=evidence),)


class TestTheFallbacksTheLedgerReplacesStayVisible(TestCase):
    def test_status_names_each_fallback_still_in_place_and_what_removing_it_waits_for_and_exits_zero(self) -> None:
        code, text = asks("status")

        held = status_json()["retirements"]
        assert code == 0
        assert [(row["state"], row["modules"]) for row in held] == [
            ("held", ["teatree.core.handover"]),
            ("held", ["teatree.cli.loop.owner"]),
        ]
        assert "RETIREMENT HELD session-handover carrier" in text
        assert "RETIREMENT HELD attended loop election" in text

    def test_a_fallback_removed_without_a_cleared_retirement_is_a_breach_and_status_exits_nonzero(self) -> None:
        removals = (
            (GONE, "", ""),
            (GONE, "owner message", ""),
            (GONE, "", "seven-day read"),
            (GONE_WITH_ITS_PACKAGE, "", ""),
        )
        for module, decision, evidence in removals:
            with (
                self.subTest(module=module, decision=decision, evidence=evidence),
                patch.object(retirements, "RETIREMENTS", removed(module, decision=decision, evidence=evidence)),
            ):
                code, text = asks("status")

                assert code == 1
                assert [row["state"] for row in status_json()["retirements"]] == ["breached"]
                assert "RETIREMENT BREACHED old carrier" in text

    def test_a_cleared_retirement_may_remove_its_module_and_is_no_longer_listed(self) -> None:
        with patch.object(
            retirements, "RETIREMENTS", removed(GONE, decision="owner message", evidence="seven-day read")
        ):
            code, _ = asks("status")

            assert code == 0
            assert status_json()["retirements"] == []
