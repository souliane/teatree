"""Fixtures for the intake-slot and intake-notice tests: started author tickets, a colleague's issue, and one scan."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.config import UserSettings
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import ImplementedIssueMarker, Mode, ModeOverride, PullRequest, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.transition import TicketTransition
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.core.notify_types import NotifyReason
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanner_factories import _issue_intake_scanner_for
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from tests._label_events_kit import OWNER, label_event, label_history, registry
from tests._source_activity_kit import factory_logins_declared

OVERLAY = "t3-teatree"
FACTORY_BOT = "factory-bot"
FACTORY = "example-group/tooling/example-factory"
BILLINGAPI = "example-group/tooling/billingapi"
ISSUE = f"https://gitlab.com/{FACTORY}/-/work_items/{{}}"
BILLINGAPI_ISSUE = f"https://gitlab.com/{BILLINGAPI}/-/issues/{{}}"
_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="the fixture ticket's plan"),
    integration_seams=AdequacySection(none_reason="a fixture ticket touches no seam"),
    edge_cases=AdequacySection(none_reason="a fixture ticket has no edge cases"),
    test_strategy=AdequacySection(content="the test that builds this fixture"),
    acceptance_criteria=AdequacySection(none_reason="the fixture declares no acceptance criteria"),
)


def ago(hours: float) -> dt.datetime:
    return timezone.now() - dt.timedelta(hours=hours)


def planned(ticket: Ticket) -> Ticket:
    PlanArtifact.record(ticket=ticket, plan_text="plan", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY)
    return ticket


def started(
    number: int | None, *, state: str = Ticket.State.WORK_STARTED, idle_hours: float = 48, overlay: str = OVERLAY
) -> Ticket:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR, state=state, overlay=overlay, issue_url=ISSUE.format(number) if number else ""
    )
    if state != Ticket.State.WORK_STARTED:
        planned(ticket)
    transition = TicketTransition.objects.create(ticket=ticket, from_state="scoped", to_state=state)
    TicketTransition.objects.filter(pk=transition.pk).update(created_at=ago(idle_hours))
    return ticket


def busy(number: int | None) -> Ticket:
    ticket = started(number)
    ticket.schedule_planning()
    return ticket


def in_review(number: int, *, state: str = Ticket.State.REVIEW_REQUESTED) -> Ticket:
    ticket = started(number, state=state)
    PullRequest.objects.create(
        ticket=ticket, url=f"https://gitlab.com/{FACTORY}/-/merge_requests/{number}", repo=FACTORY, iid=str(number)
    )
    return ticket


def claimed(ticket: Ticket, *, issue_url: str = "", linked: bool = True) -> ImplementedIssueMarker:
    return ImplementedIssueMarker.objects.create(
        overlay=ticket.overlay,
        issue_url=issue_url or ticket.issue_url,
        state=ImplementedIssueMarker.State.TICKET_CREATED if linked else ImplementedIssueMarker.State.DISPATCHED,
        ticket=ticket if linked else None,
    )


def ask_owner_about(ticket: Ticket) -> DeferredQuestion:
    question = DeferredQuestion.record("Ship it?", dedupe_marker=f"repair-stall:{ticket.pk}:shipping")
    DeferredQuestion.objects.filter(pk=question.pk).update(audience=DeferredQuestion.Audience.ADMIN_QUESTION)
    return question


def colleague_issue(iid: int, *, created: str = "2026-10-01") -> dict:
    return {
        "web_url": BILLINGAPI_ISSUE.format(iid),
        "title": f"colleague issue {iid}",
        "state": "opened",
        "created_at": f"{created}T00:00:00Z",
        "author": {"username": "colleague"},
        "labels": [],
        "assignees": [{"username": FACTORY_BOT}],
    }


def _host_listing(issues: tuple[dict, ...]) -> MagicMock:
    host = MagicMock(spec=CodeHostBackend)
    host.list_my_assigned_issues.return_value = list(issues)
    return host


def scanner(*issues: dict, limit: int) -> IssueIntakeScanner:
    host = _host_listing(issues)
    return IssueIntakeScanner(
        host=host, overlay_name=OVERLAY, readback_enabled=False, max_concurrent=limit, repo_slugs=(FACTORY, BILLINGAPI)
    )


def factory_scanner(*issues: dict, limit: int, host: CodeHostBackend | None = None) -> IssueIntakeScanner:
    backend = OverlayBackends(
        name=OVERLAY,
        hosts=(host or _host_listing(issues),),
        messaging=None,
        ready_labels=(),
        identities=("alice",),
        overlay=get_overlay(OVERLAY),
    )
    settings = UserSettings(user_identity_aliases=["alice"])
    with (
        patch("teatree.loop.scanner_factories._effective_settings_for_overlay", return_value=settings),
        patch("teatree.core.intake.concurrency.INTAKE_TICKET_BUDGET", limit),
    ):
        intake = _issue_intake_scanner_for(backend)
    assert isinstance(intake, IssueIntakeScanner)
    return intake


def scan(intake: IssueIntakeScanner, *, claim_error: Exception | None = None) -> list[ScanSignal]:
    registry()
    with label_history([label_event("add", OWNER)]):
        return scan_registered(intake, claim_error=claim_error)


def scan_registered(intake: IssueIntakeScanner, *, claim_error: Exception | None = None) -> list[ScanSignal]:
    """One scan with the forge claim stubbed: it succeeds, or raises *claim_error* when one is given."""
    claim = SimpleNamespace(sha="0" * 40, instance_id="box", lineage="a" * 32)
    with (
        patch("teatree.core.fleet.wire.heartbeat_inflight_claims"),
        patch("teatree.core.fleet.wire.acquire_issue_claim", return_value=claim, side_effect=claim_error),
        patch("teatree.core.agent_admission.agent_admission_denied_reason", return_value=None),
        factory_logins_declared({"gitlab.com": [FACTORY_BOT]}),
    ):
        return intake.scan()


def set_posture(egress: str) -> None:
    """``forbid`` pins an ``afk`` that holds every colleague action; anything else pins ``present`` (``*``)."""
    name = "afk" if egress == "forbid" else "present"
    allowed: list[str] = [] if egress == "forbid" else ["*"]
    Mode.objects.update_or_create(name=name, defaults={"entries": {}, "allowed_actions": allowed})
    ModeOverride.objects.set_override(name, reason="the posture this test exercises")


def owner_transport(case: TestCase) -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D0OWNER"
    backend.post_message.return_value = {"ok": True, "ts": "1800000000.000100"}
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0OWNER/p1800000000000100"
    case.enterContext(patch("teatree.core.notify.resolve_owner_dm_backend", return_value=(backend, NotifyReason.NONE)))
    case.enterContext(patch("teatree.core.notify.resolve_user_id", return_value="U0OWNER"))
    return backend
