"""``pr create`` on a process where two overlays are registered and none is pinned.

The worker runs ``pr create`` in-process after a shipping run, without the
``T3_OVERLAY_NAME`` pin the ``t3 <overlay>`` wrapper sets, and the image
installs more than one overlay. Every ship gate that reads overlay config
must therefore resolve the overlay the ticket records, not the ambient one,
or a bare ``get_overlay()`` raises ``Multiple overlays found``. Driven
through the real ``pr create`` entrypoint; only git, the mandatory-E2E
evidence read and the overlay registry are stubbed.
"""

from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase, override_settings

from teatree.core.management.commands._ship import checks as ship_checks
from teatree.core.models import Ticket
from tests.teatree_core.conftest import IMMEDIATE_BACKEND
from tests.teatree_core.management_commands._overlays import CloseTicketOverlay, ForbidCloseKeywordsOverlay, FullOverlay
from tests.teatree_core.pr_command._multi_overlay import ANOTHER, TEATREE, shippable_ticket, two_overlay_worker
from tests.teatree_core.pr_command._shared import _code_host

pytestmark = [
    pytest.mark.usefixtures("readable_ship_tree"),
    pytest.mark.filterwarnings(
        "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
    ),
]


class TestTheShipGatesResolveTheTicketsOverlay(TestCase):
    def setUp(self) -> None:
        self.factory = ForbidCloseKeywordsOverlay()
        self.teatree = CloseTicketOverlay()
        self.both = {ANOTHER: self.factory, TEATREE: self.teatree}

    def test_a_factory_ticket_is_judged_by_the_factory_close_keyword_rule(self) -> None:
        ticket = shippable_ticket(ANOTHER)

        with two_overlay_worker(self.both), pytest.raises(SystemExit) as refused:
            call_command("pr", "create", str(ticket.pk))

        assert "Relates to #12" in str(refused.value)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_a_teatree_ticket_passes_the_close_keyword_and_visual_qa_gates_with_its_own_overlay(self) -> None:
        ticket = shippable_ticket(TEATREE)

        with (
            two_overlay_worker(self.both) as evaluate,
            patch(
                "teatree.core.management.commands._closes_issue_crosscheck.code_host_from_overlay",
                return_value=None,
            ) as code_host,
            patch("teatree.utils.git.remote_slug", return_value="acme/backend"),
            patch(
                "teatree.core.management.commands._ship.gates.code_host_for_repo_from_overlay",
                return_value=None,
            ) as repo_code_host,
        ):
            result = cast("dict[str, object]", call_command("pr", "create", str(ticket.pk)))

        assert "error" not in result
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED
        code_host.assert_called_once_with(TEATREE)
        repo_code_host.assert_called_once_with("/tmp/wt", TEATREE)
        assert evaluate.call_args.kwargs["overlay"] is self.teatree

    def test_a_factory_ticket_without_a_close_keyword_runs_visual_qa_with_the_factory_overlay(self) -> None:
        ticket = shippable_ticket(ANOTHER)

        with (
            two_overlay_worker(self.both) as evaluate,
            patch("teatree.utils.git.last_commit_message", return_value=("feat: x", "Relates to #12")),
        ):
            result = cast("dict[str, object]", call_command("pr", "create", str(ticket.pk)))

        assert "error" not in result
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED
        assert evaluate.call_args.kwargs["overlay"] is self.factory


class TestATicketWithoutAnOverlayKeepsTheAmbientResolution(TestCase):
    def test_a_single_registered_overlay_still_judges_it(self) -> None:
        ticket = shippable_ticket("")
        only = FullOverlay()

        with (
            two_overlay_worker({"test": only}) as evaluate,
            patch.object(ship_checks, "validate_pr_metadata", return_value=None),
        ):
            result = cast("dict[str, object]", call_command("pr", "create", str(ticket.pk)))

        assert "error" not in result
        assert evaluate.call_args.kwargs["overlay"] is only

    def test_a_single_registered_overlay_still_applies_its_close_keyword_rule(self) -> None:
        ticket = shippable_ticket("")

        with two_overlay_worker({"test": ForbidCloseKeywordsOverlay()}), pytest.raises(SystemExit) as refused:
            call_command("pr", "create", str(ticket.pk))

        assert "Relates to #12" in str(refused.value)

    def test_the_pinned_overlay_still_judges_it_when_two_aretwo_overlay_worker(self) -> None:
        ticket = shippable_ticket("")
        both = {ANOTHER: ForbidCloseKeywordsOverlay(), TEATREE: CloseTicketOverlay()}

        with two_overlay_worker(both, pinned=ANOTHER), pytest.raises(SystemExit) as refused:
            call_command("pr", "create", str(ticket.pk))

        assert "Relates to #12" in str(refused.value)


class _HostPerOverlay:
    """A backend provider whose code host for a repo is the one of the overlay it is asked for."""

    def __init__(self, hosts: dict[int, MagicMock]) -> None:
        self.hosts = hosts
        self.asked: list[object] = []

    def get_code_host_for_repo(self, overlay: object, repo_path: str) -> MagicMock | None:
        del repo_path
        self.asked.append(overlay)
        return self.hosts.get(id(overlay))


@override_settings(**IMMEDIATE_BACKEND)
class TestTheQueuedShipOpensThePrWithTheTicketsOverlayHost(TestCase):
    """``pr create`` queues ``execute_ship``; the executor must build the host of the ticket's overlay."""

    def setUp(self) -> None:
        self.factory = CloseTicketOverlay()
        self.teatree = CloseTicketOverlay()
        self.both = {ANOTHER: self.factory, TEATREE: self.teatree}
        self.factory_host = self._host("https://gitlab.example.com/acme/backend/-/merge_requests/1")
        self.teatree_host = self._host("https://github.com/acme/backend/pull/2")
        self.provider = _HostPerOverlay({id(self.factory): self.factory_host, id(self.teatree): self.teatree_host})

    @staticmethod
    def _host(url: str) -> MagicMock:
        host = _code_host()
        host.create_pr.return_value = {"web_url": url, "iid": 1}
        host.current_user.return_value = "the-bot"
        return host

    def _ship(self, ticket: Ticket) -> MagicMock:
        with (
            two_overlay_worker(self.both),
            patch(
                "teatree.core.management.commands._closes_issue_crosscheck.code_host_from_overlay",
                return_value=None,
            ),
            patch("teatree.utils.git.remote_slug", return_value="acme/backend"),
            patch("teatree.core.management.commands._ship.gates.code_host_for_repo_from_overlay", return_value=None),
            patch("teatree.core.backend_factory.get_backend_provider", return_value=self.provider),
            patch("teatree.core.runners.ship.resolve_and_reconcile_branch", return_value="feature-x"),
            patch("teatree.core.authoring_credential.unapprovable_author_refusal", return_value=""),
            patch("teatree.core.runners.ship.push_branch") as push,
            patch("teatree.core.runners.ship.git.remote_url", return_value="git@example.com:acme/backend.git"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            call_command("pr", "create", str(ticket.pk))
        return push

    def test_a_factory_ticket_is_pushed_and_opened_with_the_factory_host(self) -> None:
        ticket = shippable_ticket(ANOTHER)

        push = self._ship(ticket)

        push.assert_called_once()
        self.factory_host.create_pr.assert_called_once()
        self.teatree_host.create_pr.assert_not_called()
        assert self.provider.asked == [self.factory]
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED
        assert ticket.extra["pr_urls"] == ["https://gitlab.example.com/acme/backend/-/merge_requests/1"]

    def test_a_teatree_ticket_is_pushed_and_opened_with_the_teatree_host(self) -> None:
        ticket = shippable_ticket(TEATREE)

        push = self._ship(ticket)

        push.assert_called_once()
        self.teatree_host.create_pr.assert_called_once()
        self.factory_host.create_pr.assert_not_called()
        assert self.provider.asked == [self.teatree]
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED
