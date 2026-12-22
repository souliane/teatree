"""A ticket with no issue URL is scoped for mandatory E2E by the repos of its registered worktrees.

A self-improvement ticket has an empty ``issue_url``; without this its factory diff ran the
fail-closed classifier and ``pr create`` was refused. The controls are the cases that must stay
refused: no worktree, an unknown repo name, and any worktree in the frontend.
"""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.gates.e2e_repo_scope import covers_repo
from teatree.core.models import Ticket, Worktree
from teatree.merge_gates.mandatory_e2e_ticket_repos import ticket_is_confined_to, ticket_repo_slugs
from teatree.seam_default.overlay import DefaultOverlay

pytestmark = pytest.mark.usefixtures("e2e_scene")

_SHA = "d" * 40
_REFUSED = "[gate:e2e_mandatory] REFUSED"
_IMPACTING = "deploy/token_pool.sh"
_FACTORY_SLUG = "example-group/tooling/example-factory"
_FRONTEND_ISSUE = "https://gitlab.com/example-group/example-client/-/work_items/86"
_FACTORY_ISSUES = "https://gitlab.com/example-group/tooling/example-factory/-/work_items"
_FACTORY_ISSUE = f"{_FACTORY_ISSUES}/701"

_CLASSIFIED_WORKTREES: dict[str, tuple[str, ...]] = {
    "no worktree": (),
    "unknown repo": ("a-repo-the-overlay-does-not-know",),
    "frontend": ("example-client",),
    "factory beside the frontend": ("example-factory", "example-client"),
}


def _ticket(issue_url: str, *repo_names: str) -> Ticket:
    ticket = Ticket.objects.create(issue_url=issue_url, overlay="t3-teatree")
    for name in repo_names:
        Worktree.objects.create(overlay="t3-teatree", ticket=ticket, repo_path=name, branch=f"{ticket.pk}-fix")
    return ticket


def _verdict(ticket: Ticket) -> str:
    with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=DefaultOverlay()):
        return evaluate_e2e_mandatory(ticket, read_head=lambda: _SHA, read_diff=lambda: [_IMPACTING])


class TestTheGateVerdict(TestCase):
    def test_a_ticket_with_no_repo_holds_when_its_scope_cannot_be_read(self) -> None:
        ticket = _ticket("")
        with patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", side_effect=ValueError("scope unreadable")):
            assert "DID NOT RUN" in _verdict(ticket)

    def test_a_factory_ticket_with_no_issue_url_passes(self) -> None:
        assert _verdict(_ticket("", "example-factory")) == ""

    def test_a_full_project_path_keeps_its_namespace_in_the_gate_decision(self) -> None:
        assert _verdict(_ticket("", _FACTORY_SLUG)) == ""
        assert _verdict(_ticket("", "another-group/example-factory")).startswith(_REFUSED)

    def test_a_ticket_spanning_several_exempt_repos_passes(self) -> None:
        assert _verdict(_ticket("", "example-factory", "example-product")) == ""

    def test_a_ticket_with_no_issue_url_stays_on_the_classifier(self) -> None:
        for name, repo_names in _CLASSIFIED_WORKTREES.items():
            with self.subTest(worktrees=name):
                assert _verdict(_ticket("", *repo_names)).startswith(_REFUSED)

    def test_a_frontend_issue_url_keeps_the_ticket_on_the_classifier_whatever_its_worktrees(self) -> None:
        assert _verdict(_ticket(_FRONTEND_ISSUE, "example-factory")).startswith(_REFUSED)

    def test_a_frontend_worktree_under_another_repos_issue_url_is_not_exempt(self) -> None:
        for number, repo_names in enumerate((("example-client",), ("example-factory", "example-client"))):
            with self.subTest(worktrees=repo_names):
                assert _verdict(_ticket(f"{_FACTORY_ISSUES}/{number}", *repo_names)).startswith(_REFUSED)

    def test_worktrees_of_exempt_repos_under_an_exempt_issue_url_stay_exempt(self) -> None:
        assert _verdict(_ticket(_FACTORY_ISSUE, "example-factory", "example-product")) == ""

    def test_an_unresolved_worktree_keeps_the_ticket_on_the_classifier(self) -> None:
        assert _verdict(_ticket(_FACTORY_ISSUE, "a-repo-the-overlay-does-not-know")).startswith(_REFUSED)

    def test_a_covered_project_or_alias_in_another_case_still_counts(self) -> None:
        for number, name in enumerate(("EXAMPLE-GROUP/EXAMPLE-CLIENT", "EXAMPLE-CLIENT"), start=1):
            with self.subTest(name=name):
                assert _verdict(_ticket(f"{_FACTORY_ISSUES}/{number}", name)).startswith(_REFUSED)


class TestTicketRepoSlugs(TestCase):
    def test_a_declared_project_can_be_named_workspace(self) -> None:
        slug = "example-org/workspace"
        overlay = DefaultOverlay()
        with patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=(slug,)):
            assert covers_repo(overlay, slug)

    def test_case_folded_declared_names_also_prove_a_ticket_is_confined(self) -> None:
        ticket = _ticket("", "EXAMPLE-FACTORY")

        assert ticket_repo_slugs(ticket) == (_FACTORY_SLUG,)
        assert ticket_is_confined_to(ticket, _FACTORY_SLUG)

    def test_worktree_names_resolve_to_project_paths(self) -> None:
        assert ticket_repo_slugs(_ticket("", "example-factory")) == (_FACTORY_SLUG,)

    def test_a_worktree_registered_by_its_project_path_resolves_to_it(self) -> None:
        assert ticket_repo_slugs(_ticket("", _FACTORY_SLUG)) == (_FACTORY_SLUG,)

    def test_the_issue_url_and_the_worktrees_both_count_each_repo_once(self) -> None:
        assert ticket_repo_slugs(_ticket(_FACTORY_ISSUE, "example-factory", "example-client")) == (
            _FACTORY_SLUG,
            "example-group/example-client",
        )
