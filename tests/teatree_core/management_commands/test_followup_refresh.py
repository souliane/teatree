"""``followup refresh`` is what ``full-status`` shows: the ledger's own counts, plus whatever the overlay adds."""

from typing import cast
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from tests.teatree_core.conftest import CommandOverlay


class _CountingOverlay(CommandOverlay):
    def get_status_counts(self) -> dict[str, int]:
        return {"widgets_open": 3}


class TestFollowupRefresh(TestCase):
    def test_an_overlay_without_counts_adds_none(self) -> None:
        with patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": CommandOverlay()}):
            counts = cast("dict[str, int]", call_command("followup", "refresh"))

        assert counts == {"tickets": 0, "tasks": 0, "open_tasks": 0}

    def test_the_overlays_counts_are_shown_with_the_ledgers(self) -> None:
        with patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": _CountingOverlay()}):
            counts = cast("dict[str, int]", call_command("followup", "refresh"))

        assert counts == {"tickets": 0, "tasks": 0, "open_tasks": 0, "widgets_open": 3}
