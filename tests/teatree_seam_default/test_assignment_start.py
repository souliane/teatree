"""Assignment is honoured when an operator made it, in ``company``; in ``personal`` it always asks its start card."""

import ast
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import Client
from django.urls import reverse

import teatree
from teatree.auto_tickets import AUTO_TICKETS_SETTING
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake.ticket_repos import record_ticket_repos
from teatree.core.intake.ticket_start_approval import sweep as start_card_sweep
from teatree.core.models import DeferredQuestion, Task, Ticket
from teatree.core.models.operator_identity import canonical_operator_key
from teatree.core.models.ticket_start_record import StartCard, StartSource, approve_start, start_approval, start_refusal
from teatree.core.overlay_loader import get_overlay
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.base import ScannerError
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets import ended_wait
from teatree.started_tickets.sweep import sweep as started_tickets_sweep
from teatree.ticket_intake import intake_start_gate
from teatree.ticket_intake.standing_start import ordered_start_approval
from teatree.types import RawAPIDict
from tests._label_events_kit import COLLEAGUE, OWNER, assignment_history, assignment_note, registry
from tests._source_activity_kit import factory_logins_declared
from tests._start_gate import at_a_terminal
from tests.teatree_started_tickets.test_started_tickets_delivery import _active, _forge
from tests.teatree_started_tickets.test_started_tickets_ended_wait import _held_until_a_minute_ago
from tests.teatree_ticket_intake.test_intake_skipped_dashboard import _skipped_by_the_owner

pytestmark = [pytest.mark.django_db, pytest.mark.real_start_gate, pytest.mark.usefixtures("factory_scene")]

_BOT = "factory-bot"
_URL = "https://gitlab.com/example-group/tooling/billingapi/-/issues/1"


@pytest.fixture(autouse=True)
def _room_to_claim() -> Iterator[None]:
    registry(OWNER, COLLEAGUE)
    with patch("teatree.core.admission.measured_runtime.recorded_count", return_value=3):
        yield


def _issue(*assignees: str) -> RawAPIDict:
    return {
        "web_url": _URL,
        "title": "Safari export button change",
        "description": "The export button on the report page does nothing in Safari.",
        "state": "opened",
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-02T00:00:00Z",
        "author": {"username": OWNER},
        "labels": [],
        "assignees": [{"username": name} for name in assignees],
    }


def _scan_and_persist(issue: RawAPIDict, *, configured_bot: str = _BOT) -> None:
    host = MagicMock(spec=CodeHostBackend)
    host.list_my_assigned_issues.return_value = [issue]
    scanner = IssueIntakeScanner(host=host, overlay_name=FACTORY_OVERLAY, readback_enabled=False, can_claim=True)
    claim = SimpleNamespace(sha="0" * 40, instance_id="box", lineage="a" * 32)
    config = get_overlay(FACTORY_OVERLAY).config
    with (
        patch("teatree.core.fleet.wire.heartbeat_inflight_claims"),
        patch("teatree.core.fleet.wire.acquire_issue_claim", return_value=claim),
        patch("teatree.core.agent_admission.agent_admission_denied_reason", return_value=None),
        patch.object(config, "factory_instance_name", "vm-box"),
        factory_logins_declared({"gitlab.com": [configured_bot]}),
    ):
        persist_agent_actions(dispatch(scanner.scan()))


class TestAssignmentStart:
    def test_assignment_is_honoured_when_an_operator_made_it(self) -> None:
        with assignment_history([assignment_note(_BOT, OWNER)]):
            _scan_and_persist(_issue(_BOT))

        ticket = Ticket.objects.get(issue_url=_URL)
        approval = start_approval(ticket)
        assert approval is not None
        assert approval["source"] == StartSource.ASSIGNMENT
        assert approval["by"].startswith(f"gitlab:{OWNER} ")
        assert Task.objects.filter(ticket=ticket, phase="planning").exists()
        assert not DeferredQuestion.objects.exists()

    def test_assignment_is_honoured_when_a_second_operator_made_it(self) -> None:
        with assignment_history([assignment_note(_BOT, COLLEAGUE)]):
            _scan_and_persist(_issue(_BOT))

        assert start_approval(Ticket.objects.get(issue_url=_URL)) is not None

    def test_the_operator_who_assigned_it_is_asked_about_it_before_its_author(self) -> None:
        with assignment_history([assignment_note(_BOT, COLLEAGUE)]):
            _scan_and_persist(_issue(_BOT))

        assert Ticket.objects.get(issue_url=_URL).requested_by == canonical_operator_key(f"gitlab:{COLLEAGUE}")

    @pytest.mark.parametrize(
        "history",
        [
            pytest.param([assignment_note(_BOT, _BOT)], id="made-by-the-bot-account"),
            pytest.param([assignment_note(_BOT, "outsider")], id="made-by-a-non-operator"),
            pytest.param([assignment_note(_BOT, None)], id="note-without-an-author"),
            pytest.param([], id="no-event"),
            pytest.param(lambda _request: httpx.Response(503), id="history-unreadable"),
        ],
    )
    def test_assignment_is_not_honoured_unless_an_operator_made_it(self, history: object) -> None:
        with (
            assignment_history(history),  # type: ignore[arg-type]
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=_issue(_BOT)),
        ):
            _scan_and_persist(_issue(_BOT))
            record_ticket_repos(Ticket.objects.get(issue_url=_URL), ["app"])
            start_card_sweep()

        ticket = Ticket.objects.get(issue_url=_URL)
        assert start_approval(ticket) is None
        assert start_refusal(ticket) is not None
        assert not Task.objects.filter(ticket=ticket, phase="planning").exists()
        assert StartCard.is_out(ticket)

    def test_an_assignment_to_someone_else_starts_nothing_and_asks_nothing(self) -> None:
        with assignment_history([assignment_note(COLLEAGUE, OWNER)]):
            _scan_and_persist(_issue(COLLEAGUE))

        assert not Ticket.objects.exists()
        assert not DeferredQuestion.objects.exists()

    def test_there_is_no_fallback_to_the_calling_users_login(self) -> None:
        host = MagicMock(spec=CodeHostBackend)
        host.current_user.return_value = OWNER
        scanner = IssueIntakeScanner(host=host, overlay_name=FACTORY_OVERLAY, readback_enabled=False, can_claim=True)

        with (
            factory_logins_declared({"gitlab.com": []}),
            pytest.raises(ScannerError, match="no factory bot account is configured"),
        ):
            scanner.scan()

        assert not host.list_my_assigned_issues.called
        assert not host.current_user.called


@contextmanager
def _the_owners_instance(*, assignee: str = OWNER) -> Iterator[None]:
    """A personal instance whose factory identity is the owner's own login, which assigned the issue to *assignee*."""
    config = get_overlay(FACTORY_OVERLAY).config
    with (
        patch.dict(os.environ, {MODE_SETTING: "personal", AUTO_TICKETS_SETTING: "intake"}),
        patch.object(config, "factory_instance_name", "vm-box"),
        factory_logins_declared({"gitlab.com": [OWNER]}),
        patch("teatree.ticket_intake.standing_start.read_issue", return_value=_issue(assignee)),
        assignment_history([assignment_note(assignee, OWNER)]),
    ):
        yield


def _approval_of(ticket: Ticket) -> tuple[str, str]:
    approval = start_approval(ticket)
    assert approval is not None
    return approval["by"], approval["source"]


class TestInPersonalModeAStartThePersonOrders:
    @pytest.mark.parametrize(
        ("assignee", "who", "status"),
        [
            pytest.param(OWNER, "admin", 302, id="a-signed-in-admin"),
            pytest.param(COLLEAGUE, "admin", 400, id="assigned-to-someone-else"),
            pytest.param(OWNER, "no-role", 302, id="a-signed-in-user-with-no-role"),
            pytest.param(OWNER, "nobody", 302, id="nobody-signed-in"),
        ],
    )
    def test_in_personal_mode_the_dashboard_s_start_now_starts_an_assigned_issue_for_a_signed_in_admin_only(
        self, assignee: str, who: str, status: int
    ) -> None:
        client = Client()
        if who != "nobody":
            client.force_login(get_user_model().objects.create_user("dash-user", is_staff=who == "admin"))
        with patch.object(intake_start_gate, "close_issue_not_planned", return_value=""):
            _skipped_by_the_owner()

        with _the_owners_instance(assignee=assignee):
            response = client.post(reverse("dash:skipped_start", args=["start"]), {"url": _URL})

        starts = who == "admin" and assignee == OWNER
        assert response.status_code == status
        assert [task.phase for task in Task.objects.filter(ticket__issue_url=_URL)] == (["planning"] if starts else [])
        assert [_approval_of(ticket)[1] for ticket in Ticket.objects.all()] == (
            [StartSource.ASSIGNMENT] if starts else []
        )

    def test_in_personal_mode_the_start_command_starts_nothing_without_a_terminal_and_says_how_to(self) -> None:
        with _the_owners_instance(), pytest.raises(CommandError, match=r"no ticket was started.*start card.*dashboard"):
            call_command("intake_skipped", "start", _URL)

        assert not Ticket.objects.exists()

    def test_at_a_terminal_a_registered_admin_starts_the_assigned_issue(self) -> None:
        with _the_owners_instance(), at_a_terminal(OWNER):
            call_command("intake_skipped", "start", _URL)

        assert _approval_of(Ticket.objects.get(issue_url=_URL)) == (f"operator:{OWNER}", StartSource.TERMINAL)

    @pytest.mark.parametrize("approved", [True, False])
    def test_in_personal_mode_an_ended_wait_resumes_an_approved_ticket_and_approves_no_other(
        self, *, approved: bool
    ) -> None:
        ticket = _held_until_a_minute_ago(2101)
        if approved:
            approve_start(ticket, by="an-admin", source=StartSource.CARD)

        with _the_owners_instance(), _forge():
            started_tickets_sweep()

        ticket.refresh_from_db()
        assert [task.phase for task in _active(ticket)] == (["planning"] if approved else [])
        assert ended_wait.held_reason(ticket) == ("" if approved else ended_wait.NOT_THE_FACTORYS)
        assert (start_approval(ticket) or {}).get("source") == (StartSource.CARD if approved else None)

    def test_a_start_with_an_assignment_for_approval_has_one_door_which_the_signed_in_dashboard_alone_reaches(
        self,
    ) -> None:
        assert _modules_naming_assignment_approval() == {"ticket_intake/standing_start.py"}
        assert _callers("start_ordered_issue") == {("seam_default/review_facet.py", "start_or_requeue_skipped")}
        assert _callers("start_or_requeue") == {("dash/views/health.py", "skipped_start")}


def _modules_naming_assignment_approval() -> set[str]:
    source = Path(teatree.__file__).parent
    return {
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if any(
            isinstance(node, ast.Attribute) and node.attr == "ASSIGNMENT"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }


def _callers(name: str) -> set[tuple[str, str]]:
    source = Path(teatree.__file__).parent
    return {
        (path.relative_to(source).as_posix(), function.name)
        for path in source.rglob("*.py")
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        and name
        in {
            getattr(node.func, "id", getattr(node.func, "attr", ""))
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
        }
    }


class TestAssignmentStartByMode:
    @pytest.mark.parametrize(
        ("mode", "identity", "assigner", "starts"),
        [
            pytest.param("personal", OWNER, OWNER, False, id="personal-self-assigned"),
            pytest.param("personal", OWNER, COLLEAGUE, False, id="personal-colleague-assigned"),
            pytest.param("personal", OWNER, "outsider", False, id="personal-other-assigned"),
            pytest.param("personal", _BOT, OWNER, False, id="personal-a-bot-identity-the-owner-assigned"),
            pytest.param("", _BOT, OWNER, True, id="company-owner-assigned"),
            pytest.param("", _BOT, COLLEAGUE, True, id="company-colleague-assigned"),
            pytest.param("", _BOT, "outsider", False, id="company-other-assigned"),
        ],
    )
    def test_an_assignment_starts_work_only_in_company_and_personal_always_asks_its_card_first(
        self, mode: str, identity: str, assigner: str, *, starts: bool
    ) -> None:
        with (
            patch.dict(os.environ, {MODE_SETTING: mode, AUTO_TICKETS_SETTING: "intake"}),
            assignment_history([assignment_note(identity, assigner)]),
            patch("teatree.ticket_intake.standing_start.read_issue", return_value=_issue(identity)),
        ):
            _scan_and_persist(_issue(identity), configured_bot=identity)
            record_ticket_repos(Ticket.objects.get(issue_url=_URL), ["app"])
            start_card_sweep()

        ticket = Ticket.objects.get(issue_url=_URL)
        assert (start_approval(ticket) is not None, StartCard.is_out(ticket)) == (starts, not starts)
        assert Task.objects.filter(ticket=ticket, phase="planning").exists() is starts

    def test_an_unreadable_mode_keeps_the_assignment_from_approving_an_ordered_start(self) -> None:
        with _the_owners_instance(), patch.dict(os.environ, {MODE_SETTING: "unknown"}):
            assert ordered_start_approval(_URL, _issue(OWNER)) is None
