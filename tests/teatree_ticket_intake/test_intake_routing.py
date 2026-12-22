from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.management.commands._workspace.ticket_intake import RawTicketInputs, build_intake
from teatree.core.overlay_loader import get_overlay, reset_overlay_cache
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.intake_routing import human_only, route_repos

pytestmark = pytest.mark.usefixtures("factory_scene")

TRACKER = "example-group/tracker"
URL = f"https://gitlab.com/{TRACKER}/-/issues/8"


class TestATrackerIssueNamesNoRepositoryOfItsOwn(TestCase):
    def setUp(self) -> None:
        self.registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: {}}})
        self.enterContext(patch("teatree.config.load_config", return_value=self.registry))
        reset_overlay_cache()
        self.addCleanup(reset_overlay_cache)

    def test_a_tracker_issue_names_no_repository_whatever_its_labels_say(self) -> None:
        with patch("teatree.forge_client.gitlab_issues.GitLabIssues.get", return_value={"labels": ["api"]}) as read:
            intake = build_intake(
                get_overlay(FACTORY_OVERLAY), RawTicketInputs(URL, "", variant="", description="x", take_over=False)
            )

        assert intake.repo_names == []
        read.assert_not_called()

    def test_a_tracker_issue_works_on_the_repositories_its_caller_names(self) -> None:
        intake = build_intake(
            get_overlay(FACTORY_OVERLAY),
            RawTicketInputs(URL, "example-product,example-client", variant="", description="x", take_over=False),
        )

        assert intake.repo_names == ["example-product", "example-client"]

    def test_multiple_route_labels_to_one_repository_are_deduplicated(self) -> None:
        assert route_repos(["api", "UI"], (("ui", "app"), ("api", "app"))) == ("app",)

    def test_a_route_with_an_empty_label_routes_no_issue(self) -> None:
        assert route_repos(["backend"], (("", "app"), ("  ", "web"))) == ()


@pytest.mark.parametrize(
    ("labels", "reserved"),
    [
        (["t3-human-only"], True),
        (["T3-Human-Only", "backend"], True),
        (["backend", "api"], False),
        (["factory-human-only"], False),
        ([], False),
    ],
)
def test_only_the_human_only_label_reserves_an_issue_for_a_person(labels: list[str], *, reserved: bool) -> None:
    assert human_only(labels) is reserved
