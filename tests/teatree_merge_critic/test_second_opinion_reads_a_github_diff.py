"""The second opinion counts a pull request's diff in the names GitHub gives it, every page of it."""

import json
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.backends.github import GitHubCodeHost
from teatree.core.models import MergeClear, Ticket
from teatree.merge_critic.second_opinion import ask_second_opinion, forge_diffstat
from teatree.types import RawAPIDict
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._second_opinion_kit import ALLOW, FakeForge

SLUG = "acme/shop"
HEAD = "e49ed9ba4432ddd2bf071a1e5155200de9a547e2"
PR_ID = 6146
FILES = f"/repos/{SLUG}/pulls/{PR_ID}/files?per_page=100"
#: What GitHub answered for a pull request that adds one document; the repository renamed and the patch cut.
RECORDED = json.loads((Path(__file__).parents[1] / "fixtures/github/pull_files_one_added.json").read_text("utf-8"))


def _clear(ticket: Ticket | None = None) -> MergeClear:
    return MergeClear(ticket=ticket, pr_id=PR_ID, slug=SLUG, host_kind="github", reviewed_sha=HEAD)


def _served(fake: FakeGitHub) -> list[RawAPIDict]:
    with fake.serving():
        return GitHubCodeHost(token=TOKEN).get_pr_diff(repo=SLUG, pr_iid=PR_ID)


def _stat(diffs: list[RawAPIDict]) -> str:
    with FakeForge(diffs=diffs, head=HEAD).serving():
        return forge_diffstat(_clear(), SLUG, HEAD)


def _modified(first: int, last: int) -> list[RawAPIDict]:
    return [
        {"filename": f"src/f{n}.py", "status": "modified", "additions": 2, "deletions": 1} for n in range(first, last)
    ]


class TestAGitHubDiffIsCounted(TestCase):
    def test_a_recorded_answer_gives_its_file_and_its_line_counts(self) -> None:
        fake = FakeGitHub()
        fake.answer("GET", FILES, RECORDED)

        stat = _stat(_served(fake))

        assert stat.startswith("1 files changed, 106 added, 0 removed:")
        assert "docs/smoke/SMOKE_RUBRIC.md" in stat

    def test_every_page_of_a_long_answer_is_counted(self) -> None:
        fake = FakeGitHub()
        second = f"{FILES}&page=2"
        fake.answer("GET", FILES, _modified(0, 100), headers={"link": f'<https://api.github.com{second}>; rel="next"'})
        fake.answer("GET", second, _modified(100, 135))

        assert _stat(_served(fake)).startswith("135 files changed, 270 added, 135 removed:")

    def test_a_rename_and_a_removal_are_named_as_such(self) -> None:
        renamed = {"filename": "src/new.py", "previous_filename": "src/old.py", "status": "renamed"}
        removed = {"filename": "src/gone.py", "status": "removed", "additions": 0, "deletions": 9}

        stat = _stat([{**renamed, "additions": 0, "deletions": 0}, removed])

        assert stat.startswith("2 files changed, 0 added, 9 removed:")
        assert "src/old.py => src/new.py, src/gone.py (deleted)" in stat

    def test_a_merge_whose_checkout_moved_on_is_judged_on_the_pull_requests_own_statistics(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        with (
            FakeForge(diffs=RECORDED, head=HEAD).serving(),
            patch("teatree.merge_critic.second_opinion.dispatch_worktree_path", return_value="/checkout"),
            patch("teatree.merge_critic.second_opinion.git.head_sha", return_value="4" * 40),
            patch("teatree.merge_critic.second_opinion.credentialed_harness"),
            patch("teatree.agents.one_shot.run_one_shot_strict", return_value=ALLOW) as model,
        ):
            ask_second_opinion(command="squash-merge", ticket=ticket, head=HEAD, clear=_clear(ticket), slug=SLUG)

        assert "Diff statistics: 1 files changed, 106 added, 0 removed:" in str(model.call_args)


class TestWhatCannotBeCountedIsSaid(TestCase):
    def test_a_file_whose_diff_the_forge_withholds_is_named_as_not_counted(self) -> None:
        read = {"old_path": "a.py", "new_path": "a.py", "diff": "@@ -1 +1,2 @@\n-gone\n+one\n+two\n"}
        withheld = {"old_path": "big.json", "new_path": "big.json", "diff": "", "too_large": True}

        assert _stat([read, withheld]).startswith("2 files changed, 2 added, 1 removed, 1 of them without line counts:")

    def test_a_row_without_a_readable_path_leaves_the_whole_diff_unread(self) -> None:
        assert _stat([*RECORDED, {"status": "modified"}]).endswith("the diff could not be read from the forge")
