from typing import cast
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.management.commands import _pr_ticket_resolve
from teatree.core.models import Ticket

from ._control_db_down import CONNECTION_REFUSED, control_db_down
from ._shared import _MOCK_OVERLAY


class TestPrCreateReadsTheControlDbReachabilityFirst(TestCase):
    """``pr create`` states an unreachable control DB instead of dying on it.

    A process that cannot open the control database used to reach ``resolve_ticket`` and die
    on a raw ``OperationalError`` that named neither the cause nor the remedy — and
    agents answered it by falling back to a raw ``gh pr create``, the workaround
    the standing rule forbids. Reachability is read BEFORE any ORM touch because it is a
    statement about where this code is running, not an exception to recover from afterwards.
    """

    def test_refuses_with_the_container_remedy_and_never_touches_the_orm(self) -> None:
        resolve = MagicMock(side_effect=Ticket.DoesNotExist)

        with (
            control_db_down(),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(_pr_ticket_resolve, "resolve_ticket", resolve),
        ):
            result = cast("dict[str, object]", call_command("pr", "create", "4242"))

        error = str(result["error"])
        assert CONNECTION_REFUSED in error
        assert "in the worker container" in str(result["hint"])
        resolve.assert_not_called()

    def test_a_reachable_database_still_gets_the_real_answer(self) -> None:
        """Anti-vacuous: a guard that always fired would mask every ORM answer.

        The test database is reachable, so the command must reach ``resolve_ticket`` and
        report the MISSING TICKET — the second, distinct cause the refusals must never
        collapse into one.
        """
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = cast("dict[str, object]", call_command("pr", "create", "4242"))

        assert "workspace ticket" in str(result["error"])
        assert "in the worker container" not in str(result["hint"])

    def test_the_ticketless_refusal_names_the_ticketless_route(self) -> None:
        """``pr create`` requires a Ticket, so the refusal names the command that does not."""
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = cast("dict[str, object]", call_command("pr", "create", "4242"))

        assert "ensure-pr" in str(result["error"])
