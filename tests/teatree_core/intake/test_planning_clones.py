"""A planner reads the code before its ticket names a repository, so the main clones are there on a new box too."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.planning_phase_block import planning_return_lines
from teatree.core.intake.ticket_checkout import planning_clones
from teatree.core.models import Ticket
from tests._git_repo import make_git_repo
from tests.teatree_core.conftest import CommandOverlay


class _DeclaringOverlay(CommandOverlay):
    """Declares two repositories: one that can be cloned from *origin*, one whose remote is gone."""

    def __init__(self, origin: Path) -> None:
        super().__init__()
        self.origin = origin

    def get_workspace_repos(self) -> list[str]:
        return ["shop", "gone"]

    def repo_clone_url(self, repo_name: str) -> str:
        return str(self.origin if repo_name == "shop" else self.origin / "missing")


class TestTheMainClonesAPlannerReads(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        origin = root / "origin"
        make_git_repo(origin)
        self.clones = root / "clones"
        self.clones.mkdir()
        overlay = _DeclaringOverlay(origin)
        self.enterContext(patch("teatree.core.intake.ticket_checkout.clone_root", return_value=self.clones))
        self.enterContext(patch("teatree.core.intake.ticket_checkout.get_overlay_for_ticket", return_value=overlay))
        self.ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/acme/shop/issues/7")

    def test_a_ticket_that_names_none_gets_each_declared_repository_that_can_be_cloned(self) -> None:
        assert planning_clones(self.ticket) == {"shop": self.clones / "shop"}
        assert f"  shop: {self.clones / 'shop'}" in planning_return_lines(self.ticket)

    def test_a_ticket_that_names_its_repositories_gets_those_alone(self) -> None:
        self.ticket.repos = ["gone"]

        assert planning_clones(self.ticket) == {}
