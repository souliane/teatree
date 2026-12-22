"""A loop's synthetic ticket takes its overlay at creation: no overlay owns the umbrella URL it anchors on."""

from collections.abc import Callable
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import Directive, DirectiveDispatch, Ticket
from teatree.core.overlay_loader import get_all_overlays, get_overlay_for_ticket, infer_overlay_for_url
from teatree.loops.directive_loop.implement import schedule_directive_implementation
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests._factory_label_forge_kit import FACTORY as FACTORY_PROJECT
from tests.loop_ticket_git import installed_package_without_git

pytestmark = pytest.mark.usefixtures("factory_scene")

FACTORY_OVERLAY = "t3-teatree"
SCOPED_OVERLAY = "t3-teatree"
OWNER_DM_URL = f"{SYNTHETIC_LOOP_UMBRELLA_URL}#slack=D000000000/1760000000.000100/dm"

Producer = Callable[[str], Ticket]


def _interpret_ticket(scope: str) -> Ticket:
    directive = Directive.objects.capture("max 1 MR per repo", source=Directive.Source.CLI, scope_overlay=scope)
    row = DirectiveDispatch.enqueue(directive=directive, contract="interpret it")
    assert row is not None
    assert row.task is not None
    return row.task.ticket


def _implementation_ticket(scope: str) -> Ticket:
    directive = Directive.objects.capture("max 1 MR per repo", source=Directive.Source.CLI, scope_overlay=scope)
    Directive.objects.filter(pk=directive.pk).update(state=Directive.State.ADMITTED)
    directive.refresh_from_db()
    schedule_directive_implementation(directive)
    directive.refresh_from_db()
    assert directive.ticket is not None
    return directive.ticket


PRODUCERS: dict[str, Producer] = {
    "interpret": _interpret_ticket,
    "implementation": _implementation_ticket,
}


class TestASyntheticLoopTicketTakesItsOverlayAtCreation(TestCase):
    def setUp(self) -> None:
        factory_only = patch.object(get_all_overlays()[FACTORY_OVERLAY].config, "workspace_repos", [FACTORY_PROJECT])
        self.enterContext(factory_only)
        assert infer_overlay_for_url(f"{SYNTHETIC_LOOP_UMBRELLA_URL}#directive=1") == ""
        assert infer_overlay_for_url(FACTORY_PROJECT) == FACTORY_OVERLAY

    def test_a_blank_scope_takes_the_overlay_that_owns_the_factory_repo(self) -> None:
        for name, producer in PRODUCERS.items():
            with self.subTest(name):
                ticket = producer("")

                assert ticket.overlay == FACTORY_OVERLAY
                assert type(get_overlay_for_ticket(ticket)).__name__ == "DefaultOverlay"

    def test_a_scope_takes_the_overlay_it_names(self) -> None:
        for name, producer in PRODUCERS.items():
            with self.subTest(name):
                assert producer(SCOPED_OVERLAY).overlay == SCOPED_OVERLAY

    def test_an_unknown_scope_stays_unknown_instead_of_falling_to_the_factory_overlay(self) -> None:
        ticket = _interpret_ticket("no-such-overlay")

        assert ticket.overlay == "no-such-overlay"
        with pytest.raises(ImproperlyConfigured, match="not found"):
            get_overlay_for_ticket(ticket)

    def test_a_registry_that_stops_claiming_the_factory_repo_still_lands_on_the_only_overlay(self) -> None:
        with (
            installed_package_without_git(registered_overlays=1),
            patch.object(get_all_overlays()[FACTORY_OVERLAY].config, "workspace_repos", ["t3-workspaces/elsewhere"]),
        ):
            ticket = _interpret_ticket("")

        assert ticket.overlay == FACTORY_OVERLAY

    def test_the_reattribute_sweep_leaves_every_synthetic_ticket_on_its_overlay(self) -> None:
        owner_dm = Ticket.objects.create(issue_url=OWNER_DM_URL, overlay=SCOPED_OVERLAY)
        interpret = _interpret_ticket("")
        scoped = _implementation_ticket(SCOPED_OVERLAY)

        call_command("ticket", "reconcile-overlay")

        overlays = {pk: Ticket.objects.get(pk=pk).overlay for pk in (owner_dm.pk, interpret.pk, scoped.pk)}
        assert overlays == {owner_dm.pk: SCOPED_OVERLAY, interpret.pk: FACTORY_OVERLAY, scoped.pk: SCOPED_OVERLAY}
        assert owner_dm._infer_overlay() == ""
