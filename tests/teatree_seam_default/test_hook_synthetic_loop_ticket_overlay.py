import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.core.overlay_loader import get_all_overlays, get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._factory_label_forge_kit import FACTORY as FACTORY_PROJECT

pytestmark = pytest.mark.usefixtures("factory_scene")

FACTORY_OWNER = FACTORY_OVERLAY


class TestAScopelessLoopTicketTakesTheOverlayThatOwnsTheFactoryRepo(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(get_all_overlays()[FACTORY_OWNER].config, "workspace_repos", [FACTORY_PROJECT]))
        gitless = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("teatree.paths.teatree_source_root", return_value=gitless))

    def test_it_is_the_overlay_that_lists_the_factory_repo_not_the_one_holding_the_hook(self) -> None:
        assert Ticket.creation_overlay("") == FACTORY_OWNER

    def test_a_named_scope_is_kept(self) -> None:
        assert Ticket.creation_overlay(FACTORY_OVERLAY) == FACTORY_OVERLAY

    def test_without_the_hook_core_takes_the_only_overlay_in_a_gitless_checkout(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "loop_ticket_overlay", None):
            assert Ticket.creation_overlay("") == FACTORY_OVERLAY
