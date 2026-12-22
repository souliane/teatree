"""A worktree row names its database when it is saved, so no route that creates one leaves the name blank."""

from pathlib import Path

import pytest

from teatree.core.cleanup.cleanup import cleanup_worktree
from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.provision.worktree_adopt import adopt_worktree_for_ticket
from teatree.core.runners import WorktreeProvisioner
from teatree.core.worktree.checkout_fence import claim_task_checkout_or_park
from teatree.core.worktree.occupancy import occupancy_holder
from teatree.utils.db import drop_db
from tests._cleanup_proof_kit import Scene

OVERLAY = "t3-teatree"
BRANCH = "675-feat"

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def _ticket(overlay: str = OVERLAY) -> Ticket:
    return Ticket.objects.create(overlay=overlay, issue_url="https://example.test/work_items/675")


class TestEveryRouteThatCreatesARowNamesItsDatabase:
    def test_adopting_a_checkout(self, scene: Scene) -> None:
        checkout = scene.checkout(BRANCH, commits=0)
        ticket = _ticket()

        row = adopt_worktree_for_ticket(ticket, cwd=str(checkout.path))

        row.refresh_from_db()
        assert row.db_name == row._build_db_name() == f"wt_{ticket.pk}"
        assert (row.state, row.compose_project) == (Worktree.State.CREATED, "")

    def test_the_workspace_ticket_seam(self, scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
        scene.repo()
        home = scene.root / "home"
        monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
        monkeypatch.setattr(
            "teatree.core.runners.provision.worktree_root", lambda **_: home / "workspace" / "t3-workspaces"
        )
        ticket = Ticket.objects.create(
            overlay=OVERLAY,
            issue_url="https://example.test/work_items/675",
            repos=["myrepo"],
            extra={"branch": BRANCH},
        )

        result = WorktreeProvisioner(ticket).run()

        assert result.ok, result.detail
        row = Worktree.objects.get(ticket=ticket)
        assert row.db_name == row._build_db_name() == f"wt_{ticket.pk}"
        assert (row.state, row.compose_project) == (Worktree.State.CREATED, "")

    def test_a_name_given_at_creation_is_kept(self) -> None:
        row = Worktree.objects.create(
            ticket=_ticket(), overlay=OVERLAY, repo_path="example-product", branch=BRANCH, db_name="chosen"
        )

        assert Worktree.objects.get(pk=row.pk).db_name == "chosen"


class TestAnUnprovisionedDuplicateRowDoesNotRefuseTheDispatch:
    def test_a_second_row_for_the_checkout_holds_the_reserved_name_and_the_writing_task_goes_ahead(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("teatree.core.cleanup.unshipped_work.get_data_dir", lambda namespace: scene.root / "data")
        checkout = scene.checkout(BRANCH, commits=0)
        ticket = _ticket()
        first = adopt_worktree_for_ticket(ticket, cwd=str(checkout.path))
        duplicate = Worktree.objects.create(
            ticket=ticket,
            overlay=OVERLAY,
            repo_path=first.repo_path,
            branch=first.branch,
            extra={"worktree_path": str(checkout.path)},
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.CLAIMED, claimed_by="worker-A", claimed_by_session="session-A"
        )

        refused = claim_task_checkout_or_park(Task.objects.get(pk=task.pk))

        assert duplicate.db_name == first.db_name == f"wt_{ticket.pk}"
        assert refused is None
        assert occupancy_holder(Worktree.objects.get(pk=first.pk)) is not None


class TestTearingDownARowWhoseDatabaseWasNeverCreated:
    @staticmethod
    def _row_on_a_checkout(scene: Scene, ticket: Ticket, repo: str, *, provisioned: bool = False) -> Worktree:
        checkout = scene.checkout(BRANCH, repo=repo, commits=0)
        row = Worktree.objects.create(
            ticket=ticket,
            overlay="no-such-overlay",
            repo_path=repo,
            branch=BRANCH,
            extra={"worktree_path": str(checkout.path), "clone_path": str(checkout.repo.clone)},
        )
        if provisioned:
            row.provision()
            row.save()
        return row

    def test_the_last_row_of_a_ticket_drops_only_its_own_database_if_it_exists(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ticket = _ticket("no-such-overlay")
        row = self._row_on_a_checkout(scene, ticket, "myrepo")
        commands: list[list[str]] = []
        monkeypatch.setattr("teatree.core.cleanup.cleanup.drop_db", drop_db)
        monkeypatch.setattr("teatree.utils.db.run_checked", lambda command, **_: commands.append(command))

        result = cleanup_worktree(row, respect_liveness=False, strict_hygiene=False)

        assert result.errors == []
        assert [(command[0], command[-2], command[-1]) for command in commands] == [
            ("dropdb", "--if-exists", f"wt_{ticket.pk}")
        ]
        assert not Worktree.objects.filter(pk=row.pk).exists()

    @pytest.mark.parametrize(
        "state", [Worktree.State.CREATED, Worktree.State.PROVISIONED], ids=["created-sibling", "provisioned-sibling"]
    )
    def test_a_row_whose_sibling_still_uses_the_database_drops_nothing(
        self, scene: Scene, state: Worktree.State
    ) -> None:
        ticket = _ticket("no-such-overlay")
        first = self._row_on_a_checkout(scene, ticket, "myrepo")
        sibling = self._row_on_a_checkout(scene, ticket, "otherrepo", provisioned=state == Worktree.State.PROVISIONED)
        assert Worktree.objects.get(pk=sibling.pk).state == state

        result = cleanup_worktree(first, respect_liveness=False, strict_hygiene=False)

        assert result.errors == []
        assert scene.dropped_dbs == []
        assert Worktree.objects.filter(ticket=ticket).count() == 1
