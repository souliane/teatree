# test-path: cross-cutting — the take of our own merge request through the loop harness, core and the default overlay.
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.models import PullRequest, Ticket, Worktree
from teatree.core.models.red_mr_fix_attempt import RedMrFixAttempt
from teatree.core.overlay_loader import get_overlay
from teatree.deployment_mode import MODE_SETTING
from teatree.seam_default.overlay import DefaultOverlay
from tests._git_repo import make_git_repo, run_git
from tests.teatree_loop.own_mr_ship_harness import MR_URL, SLUG, Forge
from tests.teatree_loop.test_own_mr_adoption import BRANCH, _TakeCase


class TestPersonalToken(_TakeCase):
    owner_alias = False

    def test_live_login_is_enough_to_take_in_a_factory_repository(self) -> None:
        with (
            patch.dict(os.environ, {MODE_SETTING: "personal"}),
            patch("teatree.hooks.foreign_mr_cli.cold_reader.mapping_setting", return_value={}),
            patch("teatree.forge_writes.bot_authored_repos.bot_authored_slugs", return_value={SLUG}),
            patch.object(get_overlay("t3-teatree"), "not_ours_to_fix", DefaultOverlay.not_ours_to_fix),
        ):
            self.tick()
        assert Ticket.objects.filter(issue_url=MR_URL, role=Ticket.Role.AUTHOR).exists()


class TestBranchOwnership(_TakeCase):
    def other_ticket(self, state: str, **extra: object) -> Ticket:
        return Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/acme/widgets/-/issues/3",
            role=Ticket.Role.AUTHOR,
            state=state,
            repos=[SLUG],
            extra=extra,
        )

    def test_finished_worktree_does_not_claim_the_new_request(self) -> None:
        previous = self.other_ticket(Ticket.State.RETRO_RECORDED, branch=BRANCH)
        Worktree.objects.create(ticket=previous, repo_path=SLUG, branch=BRANCH, overlay=previous.overlay)
        self.tick()
        assert PullRequest.objects.get(url=MR_URL).ticket.issue_url == MR_URL

    def test_split_branch_claim_is_respected(self) -> None:
        self.other_ticket(Ticket.State.CODED, branches={SLUG: BRANCH})
        self.tick()
        assert not Ticket.objects.filter(issue_url=MR_URL).exists()

    def test_the_same_recorded_branch_on_another_forge_does_not_block_the_take(self) -> None:
        previous = self.other_ticket(Ticket.State.CODED, branches={SLUG: BRANCH})
        previous.issue_url = f"https://github.com/{SLUG}/issues/3"
        previous.save(update_fields=["issue_url"])

        self.tick()

        assert PullRequest.objects.get(url=MR_URL).ticket.issue_url == MR_URL

    def test_a_secondary_repository_with_no_readable_origin_defers_the_take(self) -> None:
        previous = self.other_ticket(Ticket.State.CODED, branches={SLUG: BRANCH})
        previous.issue_url = "https://github.com/acme/other/issues/3"
        previous.save(update_fields=["issue_url"])

        with patch.object(get_overlay(previous.overlay), "repo_clone_url", return_value=""):
            self.tick()
        assert not Ticket.objects.filter(issue_url=MR_URL).exists()

        with patch.object(get_overlay(previous.overlay), "repo_clone_url", return_value=f"https://github.com/{SLUG}"):
            self.tick()
        assert PullRequest.objects.get(url=MR_URL).ticket.issue_url == MR_URL

    @pytest.fixture(autouse=True)
    def _workspace(self, tmp_path: Path) -> None:
        self.workspace = tmp_path

    def test_a_worktree_on_another_forge_does_not_own_the_request(self) -> None:
        checkout = make_git_repo(self.workspace / "widgets")
        run_git(checkout, "remote", "add", "origin", f"https://github.com/{SLUG}.git")
        previous = self.other_ticket(Ticket.State.CODED, branches={SLUG: BRANCH})
        Worktree.objects.create(
            ticket=previous,
            repo_path=SLUG,
            branch=BRANCH,
            overlay=previous.overlay,
            extra={"worktree_path": str(checkout)},
        )

        self.tick()

        assert PullRequest.objects.get(url=MR_URL).ticket.issue_url == MR_URL

    def test_an_unreadable_worktree_origin_leaves_the_request_unclaimed(self) -> None:
        previous = self.other_ticket(Ticket.State.CODED)
        Worktree.objects.create(
            ticket=previous,
            repo_path="widgets",
            extra={"worktree_path": "/absent/checkout"},
            branch=BRANCH,
            overlay=previous.overlay,
        )
        self.tick()
        assert not Ticket.objects.filter(issue_url=MR_URL).exists()

    def test_an_absolute_clone_path_without_an_origin_is_an_unresolved_claim(self) -> None:
        previous = self.other_ticket(Ticket.State.CODED)
        Worktree.objects.create(
            ticket=previous, repo_path="/missing/clones/widgets", branch=BRANCH, overlay=previous.overlay
        )
        self.tick()
        assert not Ticket.objects.filter(issue_url=MR_URL).exists()


class ForkListing(Forge):
    def list_my_prs(
        self, *, author: str, updated_after: str | None = None, enrich: bool = True
    ) -> list[dict[str, object]]:
        return [
            dict(row, source_project_id=2, target_project_id=1)
            for row in super().list_my_prs(author=author, updated_after=updated_after, enrich=enrich)
        ]


class TestForkCheckout(_TakeCase):
    def test_target_repository_does_not_own_the_fork_branch(self) -> None:
        self.tick(forge=ForkListing)
        assert not Ticket.objects.filter(issue_url=MR_URL, repos=[SLUG]).exists()


class MergedListing(ForkListing):
    def list_my_prs(
        self, *, author: str, updated_after: str | None = None, enrich: bool = True
    ) -> list[dict[str, object]]:
        return [dict(row, state="merged") for row in Forge.list_my_prs(self, author=author)]


class TestSourceEvidence(_TakeCase):
    def test_an_unreadable_live_head_leaves_the_fix_attempt_available(self) -> None:
        self.tick(ci="failed", live_head="")

        assert Ticket.objects.filter(issue_url=MR_URL, role=Ticket.Role.AUTHOR).exists()
        assert self.rounds() == []
        assert not RedMrFixAttempt.objects.exists()

        self.tick(ci="failed")

        assert len(self.rounds()) == 1

    def test_a_merged_request_does_not_open_a_ticket(self) -> None:
        self.tick(forge=MergedListing)
        assert not Ticket.objects.filter(issue_url=MR_URL).exists()

    def test_no_head_no_take(self) -> None:
        self.tick(sha="")
        assert not Ticket.objects.filter(issue_url=MR_URL).exists()

    def test_a_red_fork_with_an_unresolved_source_gets_no_checkout_or_fix(self) -> None:
        self.tick(forge=ForkListing, ci="failed")
        assert not self.rounds()
        assert not Ticket.objects.filter(issue_url=MR_URL).exists()

    def test_the_source_head_is_carried_to_the_checkout_worker(self) -> None:
        self.tick()
        ticket = Ticket.objects.get(issue_url=MR_URL)
        assert ticket.extra.get("mr_source") == {"repo": SLUG, "branch": BRANCH, "head": "a" * 40}

    def test_a_later_observation_updates_the_checkout_head_before_provisioning(self) -> None:
        self.tick()
        self.tick(sha="b" * 40)
        ticket = Ticket.objects.get(issue_url=MR_URL)
        assert ticket.extra.get("mr_source", {}).get("head") == "b" * 40

    def test_a_later_observation_also_updates_the_head_if_the_repo_is_stored_as_an_alias(self) -> None:
        self.tick()
        Ticket.objects.filter(issue_url=MR_URL).update(repos=["widgets"])

        self.tick(sha="b" * 40)

        ticket = Ticket.objects.get(issue_url=MR_URL)
        assert ticket.extra.get("mr_source", {}).get("head") == "b" * 40


class KnownFork(Forge):
    def list_my_prs(
        self, *, author: str, updated_after: str | None = None, enrich: bool = True
    ) -> list[dict[str, object]]:
        return [
            dict(row, source_project_id=2, source_project={"id": 2, "path_with_namespace": "fork/widgets"})
            for row in super().list_my_prs(author=author)
        ]


class TestKnownFork(_TakeCase):
    def test_a_declared_fork_is_taken_on_its_own_repository(self) -> None:
        self.declared.paths["fork-widgets"] = "fork/widgets"
        self.declared.names.append("fork-widgets")
        self.tick(forge=KnownFork)
        assert Ticket.objects.get(issue_url=MR_URL).repos == ["fork/widgets"]
