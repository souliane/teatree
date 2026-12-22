"""The mandatory-E2E gate applies only to ``example-client``; every other repo is exempt.

Every customer-visible change is exercised by that repo's E2E suite, so a repo
the overlay lists nowhere (a new service, an infrastructure repo, the factory's
own fork) is not judged by the path classifier at all. A ticket whose issue URL
yields no repo slug stays on the classifier: the gate cannot tell it is outside
the frontend, so it keeps the fail-closed reading.

The anti-vacuity controls are the frontend cases that must stay refused,
and the test-only diff that must still pass there: an allowlist that had simply
turned the gate off would fail the first, and one that had stopped classifying
would fail the second.
"""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.models import Ticket
from teatree.seam_default.overlay import DefaultOverlay
from tests._core_test_overlay import TeatreeOverlay

pytestmark = pytest.mark.usefixtures("e2e_scene")

_SHA = "c" * 40
_REFUSED = "[gate:e2e_mandatory] REFUSED"

_IMPACTING = "apps/web/src/app/order.component.ts"
_TEST_ONLY = "apps/web/src/app/order.component.spec.ts"
_UX_IMPACT_PATHS = {
    "a component": _IMPACTING,
    "a stylesheet": "apps/shop/src/app/order.component.scss",
    "a translation": "libs/shop/feature-gift-card/src/i18n/de.json",
}
_DOCS_ONLY = ["docs/architecture.md", "libs/shop/feature-gift-card/README.md"]

_FRONTEND_ISSUES = "https://gitlab.com/example-group/example-client/-/work_items"
_FRONTEND_ISSUE = f"{_FRONTEND_ISSUES}/86"
_FRONTEND_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/12"

# Each exempt repo with the diff that made it trip the gate, or the shape it ships.
_EXEMPT_REPO_CASES = {
    "the factory": (
        "https://gitlab.com/example-group/tooling/example-factory/-/work_items/74",
        "deploy/token_pool.sh",
    ),
    "billingapi ops report": (
        "https://gitlab.com/example-group/tooling/billingapi/-/issues/13",
        "docs/report.html",
    ),
    "billingapi merge request": (
        "https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/26",
        "docs/report.html",
    ),
    "skills": (
        "https://gitlab.com/example-group/skills/-/work_items/44",
        "evals/scenarios/review_flow.json",
    ),
    "skills merge request": (
        "https://gitlab.com/example-group/skills/-/merge_requests/39",
        "evals/scenarios/review_flow.json",
    ),
    "example-product": (
        "https://gitlab.com/example-group/example-product/-/issues/44",
        "clients/serializers.py",
    ),
    "example-translations merge request": (
        "https://gitlab.com/example-group/example-translations/-/merge_requests/77",
        "de/messages.json",
    ),
    "a site settings repo": (
        "https://gitlab.com/example-group/site-settings/-/issues/5",
        "site/settings.yaml",
    ),
    "a repo the overlay does not know": (
        "https://gitlab.com/elsewhere/new-repo/-/issues/1",
        _IMPACTING,
    ),
    "a same-named repo in another namespace": (
        "https://gitlab.com/elsewhere/example-client/-/issues/1",
        _IMPACTING,
    ),
}

# A ticket whose URL yields no repo slug.
_NO_SLUG_URLS = {
    "an adopted branch": "auto:101-cart-total-acme",
    "an empty URL": "",
    "a bare project URL": "https://gitlab.com/example-group/skills",
}


class TestTheHook:
    def test_the_frontend_is_the_only_repo_the_factory_overlay_names(self) -> None:
        assert DefaultOverlay().mandatory_e2e_repo_slugs() == ("example-group/example-client",)

    def test_another_overlay_keeps_the_empty_default(self) -> None:
        assert TeatreeOverlay().mandatory_e2e_repo_slugs() == ()


class TestTheGateVerdict(TestCase):
    """``evaluate_e2e_mandatory`` against the real default overlay, not a double."""

    def _verdict(self, issue_url: str, changed_files: list[str]) -> str:
        ticket = Ticket.objects.create(issue_url=issue_url, overlay="t3-teatree")
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=DefaultOverlay()):
            return evaluate_e2e_mandatory(ticket, read_head=lambda: _SHA, read_diff=lambda: changed_files)

    def test_a_frontend_work_item_is_refused_without_evidence(self) -> None:
        for number, (name, path) in enumerate(_UX_IMPACT_PATHS.items()):
            with self.subTest(change=name):
                assert self._verdict(f"{_FRONTEND_ISSUES}/{number}", [path]).startswith(_REFUSED)

    def test_a_docs_only_change_on_a_frontend_ticket_is_not_held(self) -> None:
        assert self._verdict(_FRONTEND_ISSUE, _DOCS_ONLY) == ""

    def test_a_frontend_merge_request_ticket_is_refused_too(self) -> None:
        """A reviewer ticket's ``issue_url`` is the merge request, not an issue."""
        assert self._verdict(_FRONTEND_MR, [_IMPACTING]).startswith(_REFUSED)

    def test_a_frontend_ticket_still_runs_the_classifier(self) -> None:
        """The allowlist gates the repo; it does not turn every diff in it impacting."""
        assert self._verdict(_FRONTEND_ISSUE, [_TEST_ONLY]) == ""

    def test_every_other_repo_passes_the_gate(self) -> None:
        for name, (issue_url, changed_file) in _EXEMPT_REPO_CASES.items():
            with self.subTest(repo=name):
                assert self._verdict(issue_url, [changed_file]) == ""

    def test_a_ticket_with_no_repo_slug_is_refused_for_an_impacting_diff(self) -> None:
        for name, issue_url in _NO_SLUG_URLS.items():
            with self.subTest(ticket=name):
                assert self._verdict(issue_url, [_IMPACTING]).startswith(_REFUSED)

    def test_a_ticket_with_no_repo_slug_passes_for_a_test_only_diff(self) -> None:
        for name, issue_url in _NO_SLUG_URLS.items():
            with self.subTest(ticket=name):
                assert self._verdict(issue_url, [_TEST_ONLY]) == ""

    def test_an_exempt_repo_never_reads_its_diff(self) -> None:
        def unreadable() -> list[str]:
            raise FileNotFoundError

        ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/74",
            overlay="t3-teatree",
        )
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=DefaultOverlay()):
            verdict = evaluate_e2e_mandatory(ticket, read_head=lambda: _SHA, read_diff=unreadable)

        assert verdict == ""
