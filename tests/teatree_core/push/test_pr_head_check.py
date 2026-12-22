"""``confirm_pr_head``: what a push leaves on the branch's open PR, never a claim the PR carries the pushed sha."""

from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.forge_pr_probe import PrProbe
from teatree.core.push.pr_head_check import PrHeadStatus, PrHeadVerdict, confirm_pr_head
from tests._git_repo import make_git_repo, run_git

PUSHED = "a" * 40
MR_URL = "https://gitlab.com/group/project/-/merge_requests/3"


@pytest.fixture
def gitlab_repo(tmp_path: Path) -> Path:
    path = make_git_repo(tmp_path / "gitlab-clone")
    run_git(path, "remote", "add", "origin", "https://gitlab.com/group/project.git")
    return path


def _confirm(repo: Path, *, probe: PrProbe) -> PrHeadVerdict:
    with patch("teatree.core.push.pr_head_check.find_open_pr_for_branch", return_value=probe):
        return confirm_pr_head(repo, "feature", PUSHED)


class TestConfirmPrHead:
    def test_no_open_merge_request_passes_with_a_note(self, gitlab_repo: Path) -> None:
        verdict = _confirm(gitlab_repo, probe=PrProbe.none())

        assert verdict.status is PrHeadStatus.NO_OPEN_PR
        assert verdict.ok
        assert "feature" in verdict.detail

    def test_an_open_merge_request_passes_without_a_head_comparison(self, gitlab_repo: Path) -> None:
        verdict = _confirm(gitlab_repo, probe=PrProbe.found(MR_URL))

        assert verdict.status is PrHeadStatus.NOT_CHECKED
        assert verdict.ok
        assert MR_URL in verdict.detail

    def test_an_unanswered_probe_passes_without_naming_an_open_pr(self, gitlab_repo: Path) -> None:
        verdict = _confirm(gitlab_repo, probe=PrProbe.unknown())

        assert verdict.status is PrHeadStatus.NOT_CHECKED
        assert verdict.ok
        assert PUSHED in verdict.detail
        assert "the open PR" not in verdict.detail

    def test_an_unreadable_origin_remote_is_unverifiable_and_not_ok(self, tmp_path: Path) -> None:
        not_a_repo = tmp_path / "not-a-repo"
        not_a_repo.mkdir()

        verdict = confirm_pr_head(not_a_repo, "feature", PUSHED)

        assert verdict.status is PrHeadStatus.UNVERIFIABLE
        assert not verdict.ok
        assert PUSHED in verdict.detail
