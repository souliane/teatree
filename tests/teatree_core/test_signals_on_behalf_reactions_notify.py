"""Signal-driven on-behalf reactions fire the after-receipt DM.

The per-transition emoji reaction is a post made under the user's identity
on a colleague-facing Slack message, so a
*successful* reaction (the helper actually reacted, count > 0) must be
followed by exactly one ``on_behalf_post:`` bot→user DM.

Scope guarantee: a keystone merge transition that reacts nothing
(``add_reactions_for_transition`` returns 0) must NOT emit an
after-receipt DM — the merge FSM transition itself is internal
orchestration, never a colleague-visible post.

The Slack reaction boundary is patched (``add_reactions_for_transition``); the ``notify_user`` orchestration and
the BotPing ledger run for real. The active posture is staged to PERMIT
so these tests isolate the *after*-receipt behaviour.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

import teatree.core.signals as signals_mod
from teatree.core.models import BotPing, Ticket
from tests._control_store import ControlStore
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture
from tests.teatree_core.conftest import record_confirmed_merge_for_test


class _FakeReactionPublisher:
    def __init__(self, *, transition: Callable[..., int] | None = None):
        self._transition = transition or (lambda *_a, **_k: 0)

    @staticmethod
    def has_transition_target(_ticket: object) -> bool:
        return True

    def add_reactions_for_transition(self, ticket: object, transition_name: str) -> int:
        return self._transition(ticket, transition_name)


def _patch_transition_publisher(fn: Callable[..., int]) -> AbstractContextManager[object]:
    return patch.object(signals_mod, "get_reaction_publisher", lambda: _FakeReactionPublisher(transition=fn))


def _notify_backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D-OPERATOR"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.0001"}
    backend.get_permalink.return_value = "https://slack.example/archives/D-OPERATOR/p1"
    return backend


class TestSignalsAfterReceiptDm(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        control_store.set_setting("overlays", {"acme": {"slack_user_id": "U-OPERATOR"}})
        seed_permitting_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", _notify_backend)
        self.monkeypatch = monkeypatch

    def test_keystone_merge_does_not_emit_after_receipt_dm(self) -> None:
        """A merge transition reacting nothing must NOT fire an after-receipt DM.

        The keystone §17.4 merge transitions the Ticket to MERGED. That
        FSM transition is internal orchestration — it is NOT itself a
        colleague-visible on-behalf post, so with no review message to
        react on (helper returns 0) no ``on_behalf_post:`` DM is sent.
        """
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        record_confirmed_merge_for_test(ticket)
        with _patch_transition_publisher(lambda _t, _n: 0):
            ticket.mark_merged()
            ticket.save()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert not BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:").exists()

    def test_transition_reaction_emits_after_receipt_dm_when_reacted(self) -> None:
        # No PR data: the fake publisher's return value alone drives the receipt.
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        record_confirmed_merge_for_test(ticket)
        with _patch_transition_publisher(lambda _t, _n: 1), self.captureOnCommitCallbacks(execute=True):
            ticket.mark_merged()
            ticket.save()

        ping = BotPing.objects.get(
            idempotency_key__startswith=f"on_behalf_post:ticket:{ticket.pk}:transition_reaction:mark_merged"
        )
        assert ping.status == BotPing.Status.SENT
