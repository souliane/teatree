"""A session may claim every owner obligation done only when the ledger agrees, an accepted wait included."""

import datetime as dt

from django.test import TestCase
from django.utils import timezone

from teatree.ops.models.owner_ask import OwnerAsk
from tests._owner_ask_kit import asks, core_agrees_on_the_owner, filed_ask, owner_dm, register_owner


class TestTheDoneCheck(TestCase):
    def setUp(self) -> None:
        register_owner()

    def _wait(self, ask: OwnerAsk, ts: str, *, days: int = 5) -> str:
        until = (timezone.now() + dt.timedelta(days=days)).date().isoformat()
        owner_dm(ts, text=f"wait ask {ask.pk} until {until}")
        with core_agrees_on_the_owner():
            assert asks("wait", str(ask.pk), "--until", until, "--message", ts)[0] == 0
        return until

    def test_an_open_ask_the_owner_has_not_put_on_hold_keeps_the_session_from_claiming_done(self) -> None:
        filed_ask()

        code, out = asks("status", "--done-check")

        assert code == 1
        assert "NOT DONE: 1 ask(s) still open" in out

    def test_an_ask_under_the_owners_accepted_wait_is_recorded_as_waiting_and_does_not_block(self) -> None:
        ask = filed_ask()
        until = self._wait(ask, "1730000970.000100")

        code, out = asks("status", "--done-check")

        assert code == 0, out
        assert f"WAITING until {until}" in out
        assert "NOT DONE" not in out

    def test_a_wait_that_has_ended_blocks_again(self) -> None:
        ask = filed_ask()
        self._wait(ask, "1730000980.000100")
        OwnerAsk.objects.filter(pk=ask.pk).update(wait_until=timezone.now() - dt.timedelta(minutes=1))

        assert asks("status", "--done-check")[0] == 1
