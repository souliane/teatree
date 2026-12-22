"""SessionStart picks up an unclaimed session hand-off and injects it.

The zero-copy-paste takeover: a fresh / non-owner session claims a hand-off
(targeted AT it, or parked for "next session") on SessionStart and injects
the handing session's durable-state snapshot as ``additionalContext``,
marked claimed so it injects exactly once.
"""

import contextlib
import json
import os
import tempfile
from collections.abc import Generator
from io import StringIO
from pathlib import Path

from django.test import TestCase

from hooks.scripts import session_start_delivery
from hooks.scripts.session_handover_pickup import claim_session_handover
from hooks.scripts.session_start_bootstrap import handle_session_start_bootstrap
from teatree.core.models import SessionHandover
from tests._unread_pipe import unread_stdout


def _bootstrap_stdout(data: dict) -> str:
    """Run the SessionStart handler, returning its single stdout JSON write."""
    buf = StringIO()
    with contextlib.redirect_stdout(buf):
        handle_session_start_bootstrap(data)
    return buf.getvalue()


class _RegistryIsolation(TestCase):
    """Point the loop registry + tty sink at temp paths (no real machine state).

    These tests call the handler itself; whether the plugin acts in a session is
    ``test_teatree_opt_in.py``'s subject.
    """

    def setUp(self) -> None:
        super().setUp()
        reg_dir = Path(self.enterContext(_tmp_dir()))
        self.enterContext(_env("T3_LOOP_REGISTRY_DIR", str(reg_dir)))


class TestClaimSessionHandover(_RegistryIsolation):
    def test_returns_none_when_nothing_to_claim(self) -> None:
        assert claim_session_handover("fresh", session_start_delivery.StartClaims()) is None

    def test_claims_handover_targeted_at_session(self) -> None:
        SessionHandover.objects.create_handover(from_session="prev", to_session="me", payload="WORK STATE")
        directive = claim_session_handover("me", session_start_delivery.StartClaims())
        assert directive is not None
        assert "WORK STATE" in directive
        assert "from session `prev`" in directive
        assert SessionHandover.objects.get().claimed_by == "me"

    def test_claims_parked_for_next_session(self) -> None:
        SessionHandover.objects.create_handover(from_session="prev", to_session="", payload="PARKED")
        directive = claim_session_handover("whoever", session_start_delivery.StartClaims())
        assert directive is not None
        assert "PARKED" in directive

    def test_injects_once_only(self) -> None:
        SessionHandover.objects.create_handover(from_session="prev", to_session="me", payload="WORK")
        assert claim_session_handover("me", session_start_delivery.StartClaims()) is not None
        assert claim_session_handover("me", session_start_delivery.StartClaims()) is None

    def test_a_start_whose_write_never_reaches_the_session_hands_the_handover_back(self) -> None:
        SessionHandover.objects.create_handover(from_session="prev", to_session="me", payload="WORK")
        claims = session_start_delivery.StartClaims()
        directive = claim_session_handover("me", claims)
        assert directive is not None

        with unread_stdout():
            claims.deliver(directive)

        assert "WORK" in (claim_session_handover("me", session_start_delivery.StartClaims()) or "")

    def test_a_failed_start_hands_back_only_what_it_claimed_itself(self) -> None:
        SessionHandover.objects.create_handover(from_session="prev", to_session="me", payload="DELIVERED EARLIER")
        assert claim_session_handover("me", session_start_delivery.StartClaims()) is not None
        SessionHandover.objects.create_handover(from_session="prev", to_session="me", payload="LOST NOW")
        claims = session_start_delivery.StartClaims()
        directive = claim_session_handover("me", claims)
        assert directive is not None

        with unread_stdout():
            claims.deliver(directive)

        again = claim_session_handover("me", session_start_delivery.StartClaims()) or ""
        assert "LOST NOW" in again
        assert "DELIVERED EARLIER" not in again


class TestSessionStartInjectsHandover(_RegistryIsolation):
    def test_fresh_session_directive_includes_handover_payload(self) -> None:
        SessionHandover.objects.create_handover(from_session="prev", to_session="newcomer", payload="RESUME ME")
        ctx = json.loads(_bootstrap_stdout({"session_id": "newcomer"}))["hookSpecificOutput"]["additionalContext"]
        assert "SESSION HAND-OFF RECEIVED" in ctx
        assert "RESUME ME" in ctx

    def test_session_does_not_claim_its_own_handover_on_compact_resume(self) -> None:
        SessionHandover.objects.create_handover(from_session="self", to_session="", payload="MINE")
        assert "SESSION HAND-OFF RECEIVED" not in _bootstrap_stdout({"session_id": "self", "source": "compact"})
        assert SessionHandover.objects.get().claimed_at is None


@contextlib.contextmanager
def _tmp_dir() -> Generator[str]:
    with tempfile.TemporaryDirectory() as directory:
        yield directory


@contextlib.contextmanager
def _env(var: str, value: str) -> Generator[None]:
    prior = os.environ.get(var)
    os.environ[var] = value
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = prior
