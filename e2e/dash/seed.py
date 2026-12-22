"""Shared dashboard rows for the browser lane and the visual QA server."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractUser
from django.utils import timezone

from e2e.dash.pom import SeededBoard
from teatree.core.models.config_setting import ConfigSetting
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.loop import Loop
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_start_record import StartSource, approve_start
from teatree.core.models.transition import TicketTransition
from teatree.core.review.pr_inventory import PrInventoryEntry, write_inventory
from teatree.harness_skills import SkillsHarness
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.ops.models import Operator
from teatree.provisioning.skills_cli import (
    SKILLS_CLI_VERSION,
    SKILLS_RECEIPT_VERSION,
    HarnessSkillInventory,
    InstalledSkill,
    SkillsInventoryReceipt,
)
from teatree.provisioning.skills_receipt import write_inventory_receipt
from tests.backup_artifacts import plant_unreadable_backup_folder
from tests.factories import (
    PullRequestFactory,
    SessionFactory,
    TaskAttemptFactory,
    TaskFactory,
    TicketFactory,
    TicketTransitionFactory,
)
from tests.merged_ticket_fixtures import merged_ticket, pull_request_url

LONG_SCORECARD_LINE = (
    "Scorecard MR example-repo!5313: push to merge 6.4 h (factory 3.1, own infra 0.4, review wait 2.2, "
    "external 0.7, unclassified 0.0); 1 CI-red heads; 2 rework rounds; 1 head moves after review; "
    "cleared to merged 0.6 h; 0 keystone human touches; 0 chain artifacts by hand."
)


def visual_qa_operator() -> AbstractUser:
    users = get_user_model().objects
    return users.filter(username="visual_qa").first() or users.create_superuser(
        username="visual_qa", email="", password=None
    )


def approved_ticket(**fields: object) -> Ticket:
    ticket = TicketFactory(**fields)
    approve_start(ticket, by="operator:visual_qa", source=StartSource.TERMINAL)
    return ticket


def seed_board() -> SeededBoard:
    visual_qa_operator()
    board = SeededBoard(
        backlog=TicketFactory(state=Ticket.State.NOT_STARTED, short_description="triage the inbox"),
        building=TicketFactory(state=Ticket.State.WORK_STARTED, short_description="build the widget"),
        reviewing=TicketFactory(state=Ticket.State.REVIEW_REQUESTED, short_description="awaiting cold review"),
        landed=TicketFactory(state=Ticket.State.MERGED, short_description="landed the change"),
    )
    TicketTransitionFactory(ticket=board.reviewing, from_state=Ticket.State.WORK_STARTED, to_state=Ticket.State.CODED)
    PullRequestFactory(ticket=board.reviewing)
    Loop.objects.create(name="e2e_loop", script="teatree.loops.review", delay_seconds=60)
    return board


def seed_merge_cards() -> None:
    """A measured merge carrying a long stored scorecard line, then a newer merge with no admission stamp."""
    visual_qa_operator()
    start = timezone.now() - timedelta(hours=3)
    measured = merged_ticket(5313, merged_ago=timedelta(minutes=30))
    for source, target, offset in (
        (Ticket.State.NOT_STARTED, Ticket.State.WORK_STARTED, timedelta()),
        (Ticket.State.WORK_STARTED, Ticket.State.PR_OPENED, timedelta(hours=1)),
    ):
        row = TicketTransitionFactory(ticket=measured, from_state=source, to_state=target)
        TicketTransition.objects.filter(pk=row.pk).update(created_at=start + offset)
    task = TaskFactory(ticket=measured, session=SessionFactory(ticket=measured), status=Task.Status.COMPLETED)
    Task.objects.filter(pk=task.pk).update(created_at=start, admitted_at=start)
    TaskAttemptFactory(task=task, ended_at=start + timedelta(hours=1))
    Ticket.objects.filter(pk=measured.pk).update(
        extra={"mr_scorecards": {pull_request_url(5313): {"line": LONG_SCORECARD_LINE}}}
    )
    merged_ticket(5314, merged_ago=timedelta(minutes=10))


LONG_TITLE = (
    "Replace the polling reconciliation of the merge queue with a worker that reads each forge event once, "
    "keeps the ticket state in step with the merge request, and never starves the loops behind it again"
)
LONG_BRANCH = (
    "factory/1030-feat-the-factory-dashboard-is-one-coherent-apps-with-shared-components-"
    "one-place-per-object-and-long-labels"
)
UNBROKEN = "a1b2c3d4e5" * 8
LOOP_NAME = UNBROKEN[:64]

_FACTORY_REPO = "example-group/tooling/example-factory"
_PLAN = {
    "Needs you": ("mergeable_awaiting_review", "green", "unknown", "Request independent review"),
    "Waiting on colleagues": ("", "green", "awaiting approval", "Review or merge PR"),
    "Factory working": ("ci_pending", "pending", "unknown", "Wait for CI to finish"),
    "Ready to merge or merging": ("", "green", "approved", "Review or merge PR"),
    "Blocked": ("ci_red", "red", "unknown", "Fix failing CI"),
}
_DESCRIPTIONS = tuple(
    text[: Ticket.SHORT_DESCRIPTION_MAX_LENGTH] for text in (LONG_TITLE, LONG_BRANCH, UNBROKEN, "triage the inbox")
)


def seed_layout(data_dir: Path) -> None:
    """Every audited page populated, each carrying labels at the worst lengths a run produced.

    A 200-character merge request title, a 120-character branch and an 80-character unbroken identifier,
    in a ticket, a pull request, a loop, a session, a skill, a finding, a setting and an agent request.
    """
    Operator.objects.create(gitlab_handle="visual_qa", role="admin", user=visual_qa_operator())
    seed_default_loops_and_prompts()
    Loop.objects.create(name=LOOP_NAME, script="teatree.loops.review", delay_seconds=60, description=LONG_TITLE)
    _seed_tickets()
    _seed_pull_request_inventory()
    _seed_sessions()
    _seed_findings_settings_and_requests()
    _seed_skills_receipt(data_dir / "skills" / "inventory.json")
    plant_unreadable_backup_folder(data_dir)
    seed_merge_cards()


def _seed_tickets() -> None:
    for position, state in enumerate(Ticket.State.values):
        ticket = TicketFactory(state=state, short_description=_DESCRIPTIONS[position % len(_DESCRIPTIONS)])
        PullRequestFactory(ticket=ticket, repo=LONG_BRANCH, iid=str(4200 + position), state=PullRequest.State.OPEN)
        TicketTransitionFactory(ticket=ticket, from_state=Ticket.State.NOT_STARTED, to_state=state)
    crashed = TicketFactory(state=Ticket.State.WORK_STARTED, short_description=_DESCRIPTIONS[0])
    task = TaskFactory(ticket=crashed, session=SessionFactory(ticket=crashed), status=Task.Status.FAILED)
    TaskAttemptFactory(task=task, exit_code=1, ended_at=datetime.now(UTC), error=f"crashed: {UNBROKEN}{UNBROKEN}")


def _seed_pull_request_inventory() -> None:
    now = datetime.now(UTC)
    entries = [
        PrInventoryEntry(
            url=f"https://gitlab.com/{_FACTORY_REPO}/-/merge_requests/{4300 + number}",
            repo=LONG_BRANCH,
            iid=4300 + number,
            title=LONG_TITLE,
            created_at=(now - timedelta(days=3 + number)).isoformat(),
            updated_at=(now - timedelta(hours=number)).isoformat(),
            next_task=next_task,
            decision="skip",
            ci=ci,
            approvals=approvals,
            threads="unknown",
            draft=number % 2 == 0,
            reason=reason,
            author=UNBROKEN,
            owned=True,
        )
        for number, (reason, ci, approvals, next_task) in enumerate(_PLAN.values())
    ]
    write_inventory("t3-teatree", entries)


def _seed_sessions() -> None:
    for number in range(3):
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED, short_description=_DESCRIPTIONS[number])
        task = TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket), status=Task.Status.CLAIMED)
        TaskAttempt.objects.create(
            task=task,
            model=f"claude-opus-4-8-{UNBROKEN}",
            agent_session_id=f"{UNBROKEN}{number}",
            skills_loaded=[f"t3:{UNBROKEN[:60]}", "t3:code"],
            ended_at=None if number == 0 else datetime.now(UTC),
        )


def _seed_findings_settings_and_requests() -> None:
    for number, severity in enumerate(
        (KnownIssue.Severity.CRITICAL, KnownIssue.Severity.CRITICAL, KnownIssue.Severity.WARNING)
    ):
        KnownIssue.objects.create(
            fingerprint=f"layout-{number}",
            severity=severity,
            summary=f"{LONG_TITLE} {UNBROKEN}",
            source=KnownIssue.Source.MANUAL,
            evidence_url=f"https://gitlab.com/{_FACTORY_REPO}/-/jobs/{number}",
        )
    ConfigSetting.objects.set_value("dream_umbrella_url", f"https://example.test/{UNBROKEN}")
    DeferredQuestion.record(f"{LONG_TITLE} {UNBROKEN}")


def _seed_skills_receipt(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    skill = InstalledSkill(UNBROKEN, f"/manager/{UNBROKEN}", "global", ("Claude Code",), LONG_TITLE, None, None)
    receipt = SkillsInventoryReceipt(
        SKILLS_RECEIPT_VERSION,
        datetime.now(UTC),
        SKILLS_CLI_VERSION,
        (HarnessSkillInventory(SkillsHarness.CLAUDE_CODE, (skill,)),),
    )
    write_inventory_receipt(path, receipt)
