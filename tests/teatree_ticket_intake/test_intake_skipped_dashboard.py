import logging
import re
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from teatree.core.models import ImplementedIssueMarker, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake import intake_start_gate as gate
from tests._label_events_kit import COLLEAGUE, OWNER, registry
from tests._start_card_kit import start_card

pytestmark = pytest.mark.django_db

_BOT = "factory-bot"
_AUDIT = "teatree.dash.audit"
_URL = "https://gitlab.com/example-group/tooling/billingapi/-/issues/1"
_TITLE = "Export button does nothing"


@pytest.fixture(autouse=True)
def _no_forge_close() -> Iterator[None]:
    with patch("teatree.ticket_intake.intake_start_gate.close_issue_not_planned", return_value=""):
        yield


@pytest.fixture(autouse=True)
def _operators_and_room_to_claim() -> Iterator[None]:
    registry(OWNER, COLLEAGUE)
    with patch("teatree.core.intake.concurrency.INTAKE_TICKET_BUDGET", 3):
        yield


@pytest.fixture
def staff() -> Client:
    client = Client()
    client.force_login(get_user_model().objects.create_user("dash-owner", is_staff=True))
    return client


@pytest.fixture
def csrf_staff() -> Client:
    client = Client(enforce_csrf_checks=True)
    client.force_login(get_user_model().objects.create_user("dash-owner", is_staff=True))
    return client


def _form_token(page: str, action: str) -> str:
    """The CSRF token the rendered form posting to ``action`` carries."""
    found = re.search(
        rf'action="{re.escape(action)}"[^>]*>\s*<input[^>]*name="csrfmiddlewaretoken" value="([^"]+)"', page
    )
    assert found, f"no form posting to {action} with a CSRF token"
    return found.group(1)


def _skipped_by_the_owner() -> DeferredQuestion:
    issue = {
        "web_url": _URL,
        "title": _TITLE,
        "description": "The export button on the report page does nothing in Safari.",
        "state": "opened",
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-02T00:00:00Z",
        "author": {"username": _BOT},
        "labels": ["backend"],
    }
    card = start_card(issue, requester=_BOT)
    assert card.apply_answer("never", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
    assert gate.apply_answers() == 1
    return card


def _audit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == _AUDIT]


def _health(client: Client) -> str:
    return client.get(reverse("dash:health")).content.decode()


class TestIntakeSkippedDashboard:
    def test_the_health_page_lists_a_skipped_ticket_with_its_link(self, staff: Client) -> None:
        _skipped_by_the_owner()

        body = _health(staff)

        assert "Skipped tickets" in body
        assert f'<a href="{_URL}">{_TITLE}</a>' in body
        assert _BOT in body

    def test_start_now_creates_the_ticket_and_its_planning_task_with_one_audit_line(
        self, csrf_staff: Client, caplog: pytest.LogCaptureFixture
    ) -> None:
        _skipped_by_the_owner()
        action = reverse("dash:skipped_start", args=["start"])
        token = _form_token(_health(csrf_staff), action)

        with caplog.at_level(logging.INFO, logger=_AUDIT):
            resp = csrf_staff.post(action, {"url": _URL, "csrfmiddlewaretoken": token})

        assert resp.status_code == 302
        ticket = Ticket.objects.get(issue_url=_URL)
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1
        [line] = _audit_lines(caplog)
        assert "actor=dash-owner " in line
        assert "action=intake:start " in line
        assert f"target={_URL}" in line
        assert _TITLE not in _health(csrf_staff)

    def test_put_back_in_the_queue_takes_it_off_the_list_with_one_audit_line(
        self, staff: Client, caplog: pytest.LogCaptureFixture
    ) -> None:
        _skipped_by_the_owner()

        with caplog.at_level(logging.INFO, logger=_AUDIT):
            staff.post(reverse("dash:skipped_start", args=["requeue"]), {"url": _URL})

        [line] = _audit_lines(caplog)
        assert "actor=dash-owner " in line
        assert "action=intake:requeue " in line
        assert _TITLE not in _health(staff)
        assert not Ticket.objects.exists()

    def test_a_skip_the_owner_did_not_write_is_refused_for_requeue_and_nothing_changes(self, staff: Client) -> None:
        foreign = ImplementedIssueMarker.objects.create(
            issue_url=_URL, overlay=FACTORY_OVERLAY, state=ImplementedIssueMarker.State.DECLINED
        )
        _skipped_by_the_owner()

        resp = staff.post(reverse("dash:skipped_start", args=["requeue"]), {"url": _URL})

        assert resp.status_code == 400
        foreign.refresh_from_db()
        assert foreign.state == ImplementedIssueMarker.State.DECLINED
        assert not Ticket.objects.exists()
        assert not Task.objects.exists()

    def test_start_now_refuses_an_issue_outside_the_repos_intake_scans_and_says_why(
        self, staff: Client, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=_AUDIT):
            resp = staff.post(
                reverse("dash:skipped_start", args=["start"]), {"url": "https://gitlab.com/elsewhere/repo/-/issues/1"}
            )

        assert resp.status_code == 400
        [line] = _audit_lines(caplog)
        assert "action=intake:start-refused " in line
        assert "intake scans" in line
        assert not Ticket.objects.exists()

    def test_a_get_and_an_unauthenticated_post_change_nothing(self, staff: Client) -> None:
        _skipped_by_the_owner()

        assert staff.get(reverse("dash:skipped_start", args=["start"]), {"url": _URL}).status_code == 405
        assert Client().post(reverse("dash:skipped_start", args=["start"]), {"url": _URL}).status_code == 302

        assert not Ticket.objects.exists()
        assert [row.url for row in gate.skipped_start_proposals()] == [_URL]
