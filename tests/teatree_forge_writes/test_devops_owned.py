# test-path: cross-cutting — drives the DevOps exclusion through the approvals rule and the reviewer scanner.
"""Repositories another team owns are reviewed but not merged by the factory; pin and release requests neither."""

import os
from unittest.mock import patch

from teatree.approvals.devops_owned import devops_exclusion
from teatree.core.models import ConfigSetting
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from teatree.seam_default.overlay import DefaultOverlay
from tests._declared_repos import RULED_ACTIONS, declaring, entry
from tests._owner_aliases import register_owner_aliases
from tests.teatree_loop.scanners.event_reactions._merge_request_events import AdmittedLoopsCase
from tests.teatree_loop.scanners.test_reviewer_prs_unrequested_repos import FakeForge, _mr, _present_hours

OWNER = "the-owner"
DEVOPS_SLUG = "example-group/example-infra"
PRODUCT_SLUG = "example-group/example-client"
PERSONAL = {MODE_SETTING: "personal"}


class _DeclaredRepos(AdmittedLoopsCase):
    def setUp(self) -> None:
        super().setUp()
        for name in (MODE_SETTING, PERSONAL_ACTIONS_SETTING):
            self.enterContext(patch.dict(os.environ, {name: ""}))
        self.enterContext(
            declaring(
                [
                    entry(DEVOPS_SLUG.rpartition("/")[2], DEVOPS_SLUG, owner="devops"),
                    entry(
                        PRODUCT_SLUG.rpartition("/")[2],
                        PRODUCT_SLUG,
                        product_workflow=True,
                        actions=list(RULED_ACTIONS),
                    ),
                ]
            )
        )


class TestADevopsRepositoryIsReviewedButNotItsPinsAndReleases(_DeclaredRepos):
    def setUp(self) -> None:
        super().setUp()
        register_owner_aliases(OWNER)
        self.enterContext(
            patch("teatree.loop.scanners.reviewer_prs.get_all_overlays", return_value={"t3-teatree": DefaultOverlay()})
        )

    @staticmethod
    def _naming_the_owner(slug: str, *, branch: str = "feature/widget") -> dict:
        return {**_mr(5, repo=slug, reviewers=(OWNER,)), "source_branch": branch}

    @staticmethod
    def _listed(mr: dict) -> bool:
        forge = FakeForge(open_by_repo={})
        scanner = ReviewerPrsScanner(host=forge.host(), identities=(OWNER,), overlay_name="t3-teatree")
        with _present_hours(forge):
            return scanner.decide(mr).listed

    def test_a_merge_request_naming_the_owner_in_a_devops_repository_is_reviewed_on_every_instance(self) -> None:
        with patch.dict(os.environ, PERSONAL):
            assert self._listed(self._naming_the_owner(DEVOPS_SLUG))
            assert self._listed(self._naming_the_owner(PRODUCT_SLUG))
        assert self._listed(self._naming_the_owner(DEVOPS_SLUG))

    def test_a_pin_or_release_request_is_left_alone_only_under_the_prefixes_the_instance_declares(self) -> None:
        pinned = self._naming_the_owner(PRODUCT_SLUG, branch="pin/chart-1-2")
        with patch.dict(os.environ, PERSONAL):
            assert self._listed(pinned)
            ConfigSetting.objects.set_value("pin_release_branch_prefixes", ["pin/", "release/"])
            assert not self._listed(pinned)
            assert not self._listed(self._naming_the_owner(PRODUCT_SLUG, branch="release/2026-12"))


class TestTheMergeSideExclusion(_DeclaredRepos):
    def test_an_undeclared_repository_counts_as_devops_and_a_release_bot_is_left_alone(self) -> None:
        assert devops_exclusion("group-z/unlisted", {})
        assert devops_exclusion(DEVOPS_SLUG, {})
        assert not devops_exclusion(PRODUCT_SLUG, {"author": {"username": "a-colleague"}})
        assert devops_exclusion(PRODUCT_SLUG, {"author": {"username": "release-bot", "bot": True}})
