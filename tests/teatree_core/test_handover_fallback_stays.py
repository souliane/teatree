"""The session-handover carrier, its file mirror and the attended t3-master election stay until the owner retires them."""

import os
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

import pytest
import typer
from django.test import TestCase

from teatree.cli.loop.owner import register
from teatree.config import handover_mirror_path
from teatree.core.handover import claim_handovers, create_handover, resolve_handover
from teatree.core.models import LoopLease

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
SLOT = "t3-master"
HOLDER = "attended-holder"
AUTHOR = "attended-author"
DECISION = "the narrower patch stays proposed until the owner answers"


def _hand_off(*, explicit_to: str = "") -> None:
    create_handover(
        from_session=AUTHOR,
        resolution=resolve_handover(from_session=AUTHOR, explicit_to=explicit_to, authored=DECISION),
    )


class TestTheAttendedElectionStays(TestCase):
    def test_the_live_holder_of_the_slot_is_elected_and_a_second_live_session_is_refused(self) -> None:
        won, _ = LoopLease.objects.claim_ownership(SLOT, session_id=HOLDER, owner_pid=os.getppid())
        lost, owner = LoopLease.objects.claim_ownership(SLOT, session_id="attended-other", owner_pid=os.getpid())

        assert (won, lost, owner) == (True, False, HOLDER)
        assert LoopLease.objects.ownership_status(SLOT).owner_session == HOLDER

    def test_the_claim_owner_and_release_verbs_are_still_on_the_loop_cli(self) -> None:
        app = typer.Typer()
        register(app)

        assert {"claim", "owner", "release"} <= {command.name for command in app.registered_commands}


class TestTheCarrierStays(TestCase):
    def test_a_hand_off_with_no_target_reaches_the_elected_session_only_and_once(self) -> None:
        LoopLease.objects.claim_ownership(SLOT, session_id=HOLDER, owner_pid=os.getpid())

        _hand_off()

        assert claim_handovers("attended-other") == ("", "")
        payload, origin = claim_handovers(HOLDER)
        assert (DECISION in payload, origin) == (True, AUTHOR)
        assert claim_handovers(HOLDER) == ("", "")


class TestHandoverFallbackStays:
    @pytest.mark.django_db
    def test_a_session_that_cannot_reach_the_db_is_handed_the_newest_hand_off_from_the_mirror(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.syspath_prepend(str(PLUGIN_ROOT))
        pickup = import_module("hooks.scripts.session_handover_pickup")
        start_claims = import_module("hooks.scripts.session_start_delivery").StartClaims
        _hand_off(explicit_to="attended-next")
        assert DECISION in handover_mirror_path().read_text(encoding="utf-8")

        with patch.object(pickup, "bootstrap_teatree_django", return_value=False):
            directive = pickup.claim_session_handover("attended-next", start_claims())

        assert directive is not None
        assert DECISION in directive
