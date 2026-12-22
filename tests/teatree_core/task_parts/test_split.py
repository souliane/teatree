"""Splitting a ticket gives one coding task per independent part, each in its own checkout on a local branch."""

import json
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.task_relevance import irrelevance_reason
from teatree.core.models import Task, TaskPart, Ticket, Worktree
from teatree.core.models.errors import StartNotApprovedError, TicketWaitingError
from teatree.core.models.ticket_start_record import StartSource, approve_start, refuse_start_forever
from teatree.core.models.ticket_worktree_checks import dispatch_worktree_path
from teatree.core.task_parts.specs import PartSpec, PartSpecError
from teatree.core.task_parts.split import SplitPlan
from tests._git_repo import run_git
from tests.teatree_core.task_parts._parts_kit import TICKET_BRANCH, PartedTicket, build_ticket, part_task, split

THREE = ("api=src/api/**", "ui=src/ui/**", "docs=docs/**,README.md")


@pytest.mark.parametrize(
    ("raw", "name", "globs"),
    [
        ("api=src/api/**", "api", ("src/api/**",)),
        ("docs=docs/**, README.md ,", "docs", ("docs/**", "README.md")),
    ],
)
def test_a_part_spec_names_the_part_and_the_paths_it_owns(raw: str, name: str, globs: tuple[str, ...]) -> None:
    assert PartSpec.parse(raw) == PartSpec(name, globs)


@pytest.mark.parametrize("raw", ["", "api", "api=", "=src/**", "Api Team=src/**", "-api=src/**", "a/b=src/**"])
def test_a_part_spec_without_a_plain_name_or_without_paths_is_refused(raw: str) -> None:
    with pytest.raises(PartSpecError):
        PartSpec.parse(raw)


class SplitTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parted: PartedTicket = build_ticket(Path(temporary.name))

    def _nothing_was_created(self) -> None:
        assert Task.objects.count() == 0
        assert TaskPart.objects.count() == 0
        assert Worktree.objects.count() == 1
        assert sorted(path.name for path in self.parted.checkout.parent.iterdir()) == ["widgets"]
        assert run_git(self.parted.checkout, "branch", "--list", "*--part-*") == ""

    def test_three_parts_become_three_pending_coding_tasks_each_in_its_own_checkout_on_its_own_branch(self) -> None:
        out, _ = split(self.parted, *THREE)

        listed = json.loads(out)["parts"]
        assert [part["name"] for part in listed] == ["api", "ui", "docs"]
        for name, globs in (("api", ["src/api/**"]), ("ui", ["src/ui/**"]), ("docs", ["docs/**", "README.md"])):
            task = part_task(self.parted, name)
            assert (task.phase, task.status) == ("coding", Task.Status.PENDING)
            part = task.part
            assert (part.globs, part.branch, part.base_sha) == (
                globs,
                self.parted.part_branch(name),
                self.parted.base_sha,
            )
            checkout = self.parted.part_checkout(name)
            assert run_git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == part.branch
            assert run_git(checkout, "rev-parse", "HEAD") == self.parted.base_sha
            row = Worktree.objects.get(extra__worktree_path=str(checkout))
            assert (row.ticket_id, row.branch, part.worktree_id) == (self.parted.ticket.pk, part.branch, row.pk)
            assert all(glob in task.execution_reason for glob in globs)
            assert part.branch in task.execution_reason
        assert run_git(self.parted.checkout, "rev-parse", "HEAD") == self.parted.base_sha
        assert run_git(self.parted.checkout, "rev-parse", "--abbrev-ref", "HEAD") == TICKET_BRANCH

    def test_the_parts_are_not_twins_and_the_ticket_still_resolves_its_own_checkout(self) -> None:
        split(self.parted, *THREE)

        assert [irrelevance_reason(task) for task in Task.objects.order_by("pk")] == [None, None, None]
        assert dispatch_worktree_path(self.parted.ticket) == str(self.parted.checkout)

    def test_overlapping_paths_are_reported_by_file_and_nothing_is_created(self) -> None:
        _, err = split(self.parted, "api=src/**", "ui=src/ui/**")

        assert "src/ui/page.py" in err
        assert "api" in err
        assert "ui" in err
        self._nothing_was_created()

    def test_a_dirty_ticket_checkout_is_refused_because_the_parts_are_cut_from_its_head(self) -> None:
        (self.parted.checkout / "src/api/handler.py").write_text("changed\n")

        _, err = split(self.parted, *THREE)

        assert "uncommitted" in err
        assert Task.objects.count() == 0

    def test_a_ticket_without_a_plan_decision_is_refused_like_any_coding_task(self) -> None:
        self.parted.ticket.merge_extra(pop_keys=["trivial_plan_skip"])

        _, err = split(self.parted, *THREE)

        assert "plan_missing" in err
        self._nothing_was_created()

    @pytest.mark.real_start_gate
    def test_a_start_refused_after_the_plan_was_checked_creates_nothing(self) -> None:
        approve_start(self.parted.ticket, by="operator:an-admin", source=StartSource.TERMINAL)
        plan = SplitPlan.checked(self.parted.ticket, [PartSpec.parse(raw) for raw in THREE])
        refuse_start_forever(self.parted.ticket, by="slack:U0ADMIN")

        with pytest.raises(StartNotApprovedError):
            plan.create()

        self._nothing_was_created()

    def test_a_wait_recorded_after_the_split_was_checked_creates_nothing(self) -> None:
        ticket = self.parted.ticket
        plan = SplitPlan.checked(ticket, [PartSpec.parse(raw) for raw in THREE])
        live = Ticket.objects.get(pk=ticket.pk)
        live.record_wait("Waiting for a decision", until=timezone.now() + timedelta(hours=1), set_by="example")

        with pytest.raises(TicketWaitingError, match="Waiting for a decision"):
            plan.create()

        self._nothing_was_created()

    def test_a_split_needs_two_or_more_distinctly_named_parts(self) -> None:
        refusals = {
            "at least two": ("api=src/api/**",),
            "twice": ("api=src/api/**", "api=src/ui/**"),
            "plain name": ("api=src/api/**", "ui=src/ui/**", "bad name=docs/**"),
        }
        for refusal, parts in refusals.items():
            with self.subTest(refusal=refusal):
                _, err = split(self.parted, *parts)

                assert refusal in err
                self._nothing_was_created()

    def test_a_part_whose_branch_already_exists_is_refused_before_any_checkout_is_made(self) -> None:
        run_git(self.parted.checkout, "branch", self.parted.part_branch("ui"))

        _, err = split(self.parted, *THREE)

        assert "already exists" in err
        assert Task.objects.count() == 0
        assert not self.parted.part_checkout("api").exists()
        assert run_git(self.parted.checkout, "branch", "--list", self.parted.part_branch("api")) == ""
