import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.invoking_ticket import resolve_invoking_ticket
from teatree.core.models import Ticket, Worktree


class TestInvokingTicket(TestCase):
    def test_room_precedes_environment_and_registered_worktree(self) -> None:
        room = Ticket.objects.create(overlay="teatree")
        env = Ticket.objects.create(overlay="teatree")
        worktree = Ticket.objects.create(overlay="teatree")
        path = Path("/tmp/registered-ticket-worktree")
        Worktree.objects.create(
            ticket=worktree, repo_path="project", branch="ticket", extra={"worktree_path": str(path)}
        )

        async def self_identity() -> dict[str, str]:
            await asyncio.sleep(0)
            return {"room": str(room.pk)}

        with (
            patch(
                "teatree.agents.invoking_ticket.MailboxClient.from_env",
                return_value=SimpleNamespace(self_identity=self_identity),
            ),
            patch.dict("os.environ", {"T3_TICKET_ID": str(env.pk)}),
        ):
            assert resolve_invoking_ticket(cwd=path).pk == room.pk

    def test_environment_then_registered_worktree(self) -> None:
        env = Ticket.objects.create(overlay="teatree")
        worktree = Ticket.objects.create(overlay="teatree")
        path = Path("/tmp/registered-ticket-worktree")
        Worktree.objects.create(
            ticket=worktree, repo_path="project", branch="ticket", extra={"worktree_path": str(path)}
        )
        with (
            patch("teatree.agents.invoking_ticket.MailboxClient.from_env", return_value=None),
            patch.dict("os.environ", {"T3_TICKET_ID": str(env.pk)}),
        ):
            assert resolve_invoking_ticket(cwd=path).pk == env.pk
        with (
            patch("teatree.agents.invoking_ticket.MailboxClient.from_env", return_value=None),
            patch.dict("os.environ", {"T3_TICKET_ID": ""}),
        ):
            assert resolve_invoking_ticket(cwd=path / "src").pk == worktree.pk

    def test_a_checkout_registered_at_the_home_directory_claims_no_command_run_under_it(self) -> None:
        home = Path("/tmp/invoking-ticket-home")
        Worktree.objects.create(
            ticket=Ticket.objects.create(overlay="teatree"),
            repo_path="project",
            branch="old",
            extra={"worktree_path": str(home)},
        )
        with (
            patch("teatree.agents.invoking_ticket.MailboxClient.from_env", return_value=None),
            patch.dict("os.environ", {"T3_TICKET_ID": ""}),
            patch("teatree.agents.invoking_ticket.Path.home", return_value=home),
        ):
            for cwd in (home, home / "scratch", home / "workspace" / "anything"):
                with self.subTest(cwd=str(cwd)):
                    assert resolve_invoking_ticket(cwd=cwd) is None

    def test_the_deepest_registered_checkout_wins(self) -> None:
        outer = Path("/tmp/invoking-ticket-outer")
        inner = outer / "nested" / "checkout"
        Worktree.objects.create(
            ticket=Ticket.objects.create(overlay="teatree"),
            repo_path="project",
            branch="outer",
            extra={"worktree_path": str(outer)},
        )
        expected = Ticket.objects.create(overlay="teatree")
        Worktree.objects.create(
            ticket=expected, repo_path="project", branch="inner", extra={"worktree_path": str(inner)}
        )
        with (
            patch("teatree.agents.invoking_ticket.MailboxClient.from_env", return_value=None),
            patch.dict("os.environ", {"T3_TICKET_ID": ""}),
        ):
            assert resolve_invoking_ticket(cwd=inner / "src").pk == expected.pk


class TestACwdNamesATicketOnlyFromItsOwnCheckout(TestCase):
    """An owner DM threads under a ticket only when the cwd sits in that ticket's own checkout."""

    _HOME = Path("/tmp/owner-dm-rule-home")

    def _register(self, path: Path) -> Ticket:
        ticket = Ticket.objects.create(overlay="teatree")
        Worktree.objects.create(
            ticket=ticket, repo_path="project", branch=f"t{ticket.pk}", extra={"worktree_path": str(path)}
        )
        return ticket

    def _resolve(self, cwd: Path, *, dispatched: bool = False) -> Ticket | None:
        with (
            patch("teatree.agents.invoking_ticket.MailboxClient.from_env", return_value=None),
            patch.dict(
                "os.environ",
                {"T3_TICKET_ID": "", "T3_DISPATCHED_AGENT": "1" if dispatched else "", "HOME": str(self._HOME)},
            ),
        ):
            return resolve_invoking_ticket(cwd=cwd)

    def test_a_worker_at_a_shared_home_with_six_registered_rows_names_no_ticket(self) -> None:
        for _ in range(6):
            self._register(self._HOME)

        for cwd in (self._HOME, self._HOME / "workspace" / "example-factory", self._HOME / ".local" / "coordinator"):
            with self.subTest(cwd=str(cwd)):
                assert self._resolve(cwd) is None

    def test_a_cwd_two_tickets_share_names_no_ticket(self) -> None:
        shared = Path("/tmp/owner-dm-rule-shared")
        self._register(shared)
        self._register(shared)

        assert self._resolve(shared / "src") is None

    def test_a_strict_descendant_of_its_own_checkout_still_threads(self) -> None:
        for _ in range(6):
            self._register(self._HOME)
        checkout = Path("/tmp/owner-dm-rule-checkout")
        own = self._register(checkout)

        resolved = self._resolve(checkout / "src" / "pkg")

        assert resolved is not None
        assert resolved.pk == own.pk

    def test_a_dispatched_agent_never_takes_its_ticket_from_the_cwd(self) -> None:
        checkout = Path("/tmp/owner-dm-rule-checkout")
        self._register(checkout)

        assert self._resolve(checkout / "src", dispatched=True) is None
