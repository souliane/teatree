"""The health page's skipped-tickets section and its start / requeue buttons, behind an overlay hook."""

import datetime as dt
import logging
import re
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from tests._overlay_hooks import hooked
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_URL = "https://gitlab.com/example/repo/-/issues/7"
_AUDIT = "teatree.dash.audit"


def _proposal() -> SimpleNamespace:
    return SimpleNamespace(
        url=_URL,
        title="Export button does nothing",
        requester="someone",
        skipped_at=timezone.now() - dt.timedelta(hours=5),
    )


class _FakeReview:
    def __init__(self, proposals: list[SimpleNamespace]) -> None:
        self.proposals = proposals
        self.start_or_requeue_skipped = Mock(side_effect=self._act)

    def skipped_start_proposals(self) -> list[SimpleNamespace]:
        return list(self.proposals)

    def _act(self, url: str, *, verb: str) -> tuple[bool, str]:
        if url != _URL or not self.proposals:
            return False, "not a skipped start proposal; nothing changed"
        self.proposals.clear()
        return True, "planning task #1" if verb == "start" else "queued"


def _form_token(page: str, action: str) -> str:
    """The CSRF token the rendered form posting to ``action`` carries."""
    found = re.search(
        rf'action="{re.escape(action)}"[^>]*>\s*<input[^>]*name="csrfmiddlewaretoken" value="([^"]+)"', page
    )
    assert found, f"no form posting to {action} with a CSRF token"
    return found.group(1)


def _overlays(review: object) -> dict[str, SimpleNamespace]:
    return {"fake": hooked(SimpleNamespace(), review)}


class SkippedSectionTestCase(TestCase):
    def setUp(self) -> None:
        self.review = _FakeReview([_proposal()])
        patcher = patch("teatree.dash.skipped_starts.get_all_overlays", return_value=_overlays(self.review))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _page(self) -> str:
        return self.client.get(reverse("dash:health")).content.decode()

    def test_one_skipped_proposal_renders_its_title_link_requester_and_age(self) -> None:
        body = self._page()

        assert "Skipped tickets" in body
        assert "Export button does nothing" in body
        assert f'href="{_URL}"' in body
        assert "someone" in body
        assert "5\xa0hours" in body

    def test_an_empty_list_says_so(self) -> None:
        self.review.proposals.clear()

        body = self._page()

        assert "Skipped tickets" in body
        assert "No skipped tickets." in body

    def test_post_start_calls_the_hook_once_and_writes_one_audit_line_naming_the_user(self) -> None:
        client = self.csrf_client()
        action = reverse("dash:skipped_start", args=["start"])
        token = _form_token(client.get(reverse("dash:health")).content.decode(), action)

        with self.assertLogs(_AUDIT, level=logging.INFO) as logs:
            resp = client.post(action, {"url": _URL, "csrfmiddlewaretoken": token})

        assert resp.status_code == 302
        self.review.start_or_requeue_skipped.assert_called_once_with(_URL, verb="start")
        [line] = logs.output
        username = get_user_model().objects.get(pk=self.client.session["_auth_user_id"]).get_username()
        assert f"actor={username} " in line
        assert "action=intake:start " in line
        assert f"target={_URL}" in line
        assert "after=planning task #1" in line

    def test_post_requeue_takes_the_proposal_out_of_the_section_and_writes_one_audit_line(self) -> None:
        with self.assertLogs(_AUDIT, level=logging.INFO) as logs:
            self.client.post(reverse("dash:skipped_start", args=["requeue"]), {"url": _URL})

        self.review.start_or_requeue_skipped.assert_called_once_with(_URL, verb="requeue")
        [line] = logs.output
        assert "action=intake:requeue " in line
        assert "Export button does nothing" not in self._page()

    def test_an_htmx_post_answers_the_refreshed_section(self) -> None:
        resp = self.client.post(
            reverse("dash:skipped_start", args=["requeue"]), {"url": _URL}, headers={"HX-Request": "true"}
        )

        assert resp.status_code == 200
        body = resp.content.decode()
        assert "No skipped tickets." in body
        assert "<html" not in body

    def test_a_refused_post_writes_one_refused_audit_line_and_shows_the_reason(self) -> None:
        with self.assertLogs(_AUDIT, level=logging.INFO) as logs:
            resp = self.client.post(reverse("dash:skipped_start", args=["start"]), {"url": _URL + "9"})

        assert resp.status_code == 400
        assert "not a skipped start proposal" in resp.content.decode()
        [line] = logs.output
        assert "action=intake:start-refused " in line

    def test_an_unknown_verb_is_refused_without_calling_the_hook(self) -> None:
        resp = self.client.post(reverse("dash:skipped_start", args=["delete"]), {"url": _URL})

        assert resp.status_code == 400
        self.review.start_or_requeue_skipped.assert_not_called()

    def test_a_get_changes_nothing(self) -> None:
        resp = self.client.get(reverse("dash:skipped_start", args=["start"]), {"url": _URL})

        assert resp.status_code == 405
        self.review.start_or_requeue_skipped.assert_not_called()

    def test_an_unauthenticated_post_changes_nothing(self) -> None:
        resp = Client().post(reverse("dash:skipped_start", args=["start"]), {"url": _URL})

        assert resp.status_code == 302
        assert resp.headers["Location"].startswith("/login/")
        self.review.start_or_requeue_skipped.assert_not_called()
        assert self.review.proposals

    def test_csrf_is_enforced(self) -> None:
        resp = self.csrf_client().post(reverse("dash:skipped_start", args=["start"]), {"url": _URL})

        assert resp.status_code == 403
        self.review.start_or_requeue_skipped.assert_not_called()


class NoOverlayHookTestCase(TestCase):
    def setUp(self) -> None:
        patcher = patch("teatree.dash.skipped_starts.get_all_overlays", return_value=_overlays(SimpleNamespace()))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_page_renders_without_the_section(self) -> None:
        resp = self.client.get(reverse("dash:health"))

        assert resp.status_code == 200
        assert "Skipped tickets" not in resp.content.decode()

    def test_a_post_is_refused(self) -> None:
        resp = self.client.post(reverse("dash:skipped_start", args=["start"]), {"url": _URL})

        assert resp.status_code == 400
