"""The GitLab arm of the merged-branch probes asks ``connectors.merged_branch_field``; without it core runs glab."""

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.core.overlay_loader import get_overlay
from teatree.core.worktree import branch_classification
from teatree.seam_default.credentials import FACTORY_OVERLAY

MERGED_ROW = {
    "iid": 5,
    "state": "merged",
    "source_branch": "feature",
    "sha": "head-sha",
    "merge_commit_sha": "squash-sha",
}


@pytest.fixture(autouse=True)
def fresh_probe_caches() -> Iterator[None]:
    probes = (
        branch_classification._pr_merge_commit_sha,
        branch_classification._merged_pr_head_sha,
        branch_classification._branch_pr_is_merged,
    )
    for probe in probes:
        probe.cache_clear()
    yield
    for probe in probes:
        probe.cache_clear()


class MergedProbeCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(branch_classification, "forge_for_repo", return_value="gitlab"))
        self.cli: MagicMock = self.enterContext(
            patch.object(branch_classification, "probe_host_cli", return_value="from-glab")
        )


class TestTheGitLabArmReadsTheMergedRequestOverRest(MergedProbeCase):
    def setUp(self) -> None:
        super().setUp()
        self.lookup: MagicMock = self.enterContext(
            patch("teatree.forge_client.forge_merged_lookup.merged_request", return_value=MERGED_ROW)
        )

    def test_the_merge_commit_comes_from_the_merged_request(self) -> None:
        assert branch_classification._pr_merge_commit_sha("repo", "feature") == "squash-sha"
        self.lookup.assert_called_once_with("repo", "feature")
        self.cli.assert_not_called()

    def test_the_recorded_head_comes_from_the_merged_request(self) -> None:
        assert branch_classification._merged_pr_head_sha("repo", "feature") == "head-sha"
        self.cli.assert_not_called()

    def test_a_merged_request_means_the_branch_is_merged(self) -> None:
        assert branch_classification._branch_pr_is_merged("repo", "feature") is True
        self.cli.assert_not_called()

    def test_no_merged_request_means_the_branch_is_not_merged_and_glab_is_not_asked(self) -> None:
        self.lookup.return_value = None

        assert branch_classification._branch_pr_is_merged("repo", "feature") is False
        self.cli.assert_not_called()


class TestWithoutTheHookGlabIsAsked(MergedProbeCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(get_overlay(FACTORY_OVERLAY), "merged_branch_field", None))
        self.lookup: MagicMock = self.enterContext(patch("teatree.forge_client.forge_merged_lookup.merged_request"))

    def test_the_merge_commit_is_what_glab_answers(self) -> None:
        assert branch_classification._pr_merge_commit_sha("repo", "feature") == "from-glab"
        assert self.cli.call_args.args[0][:3] == ["glab", "mr", "list"]
        self.lookup.assert_not_called()

    def test_the_recorded_head_is_what_glab_answers(self) -> None:
        assert branch_classification._merged_pr_head_sha("repo", "feature") == "from-glab"
        self.lookup.assert_not_called()

    def test_the_branch_is_merged_when_glab_names_a_request(self) -> None:
        assert branch_classification._branch_pr_is_merged("repo", "feature") is True
        self.lookup.assert_not_called()


class TestAnUnreadableOverlayRegistry(MergedProbeCase):
    def test_the_merge_commit_is_what_glab_answers(self) -> None:
        with patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")):
            assert branch_classification._pr_merge_commit_sha("repo", "feature") == "from-glab"
