"""A full day of work on a made-up web shop, so the served dashboard shows every page with something on it."""

import json
import os
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

from django.contrib.auth import get_user_model
from django.utils import timezone

from e2e.dash.seed import visual_qa_operator
from teatree.config.resolution import resolved_overlay_name
from teatree.core.forge_read import FORGE_READ_KEY
from teatree.core.loop_lease_manager import T3_MASTER_SLOT
from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import (
    DashboardPost,
    DeferredQuestion,
    KnownIssue,
    Loop,
    LoopLease,
    OperatorIdentity,
    PendingChatInjection,
    PullRequest,
    Task,
    TaskAttempt,
    Ticket,
    TicketTransition,
    WorkerGeneration,
)
from teatree.core.owner_dm.dashboard_channel import DASHBOARD_CHANNEL
from teatree.core.review.pr_inventory import PrInventoryEntry, write_inventory
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.loops.timer_reconciler import ensure_loop_timers
from teatree.ops.models import Operator
from tests.factories import (
    PullRequestFactory,
    SessionFactory,
    TaskAttemptFactory,
    TaskFactory,
    TicketFactory,
    TicketTransitionFactory,
)
from tests.merged_ticket_fixtures import merged_ticket

SHOP = "https://github.com/acme/shop"
PERSON = "github:alex"
_STATE = Ticket.State
_TICKETS = (
    (101, "Show the delivery date on the order page", _STATE.NOT_STARTED),
    (102, "Let guests check out without an account", _STATE.NOT_STARTED),
    (103, "Send the invoice as a PDF with the order mail", _STATE.SCOPED),
    (104, "Search finds products by their article number", _STATE.WORK_STARTED),
    (105, "Voucher codes work on discounted products", _STATE.WORK_STARTED),
    (106, "Product pictures load at the size they are shown", _STATE.TESTED),
    (107, "Remember the basket when a customer signs in", _STATE.REVIEW_REQUESTED),
    (108, "Refunds show up in the monthly report", _STATE.PR_OPENED),
    (109, "Out-of-stock products say when they return", _STATE.MERGED),
)
_RUNNING = ((104, "coding", 14), (105, "testing", 6), (107, "reviewing", 3), (103, "planning", 1))
_WAITING = ((106, "shipping"), (108, "reviewing"), (102, "planning"))
_FINISHED = (
    (109, "shipping", 0, "", 4),
    (106, "testing", 0, "", 11),
    (108, "coding", 0, "", 38),
    (105, "coding", 1, "crashed: the test database did not answer", 2),
    (107, "coding", 0, "", 26),
)
_PULLS = (
    (207, "Remember the basket when a customer signs in", "mergeable_awaiting_review", "green", "unknown", 1),
    (208, "Refunds show up in the monthly report", "", "green", "awaiting approval", 2),
    (204, "Search finds products by their article number", "ci_pending", "pending", "unknown", 0),
    (205, "Voucher codes work on discounted products", "ci_pending", "pending", "unknown", 0),
    (206, "Product pictures load at the size they are shown", "", "green", "approved", 1),
    (199, "Update the payment library", "ci_red", "red", "unknown", 5),
)
_NEXT_TASK = {
    "mergeable_awaiting_review": "Request independent review",
    "": "Review or merge PR",
    "ci_pending": "Wait for CI to finish",
    "ci_red": "Fix failing CI",
}
_TALK = (
    (
        190,
        "What is still open for the spring release?",
        (
            (
                2,
                "",
                (
                    "Three tickets are open:\n"
                    f"- <{SHOP}/issues/104|Search by article number>: the code is being written\n"
                    f"- <{SHOP}/issues/105|Voucher codes>: tests run now\n"
                    f"- <{SHOP}/issues/107|Remember the basket>: waits for your review\n"
                    "Nothing blocks the release."
                ),
            ),
            (5, PERSON, "Good. Please take the voucher codes first."),
            (6, "", "Done, *voucher codes* go first. Search by article number follows after it."),
        ),
    ),
    (
        55,
        "Why is the nightly backup not running?",
        (
            (
                3,
                "",
                (
                    "The loop `db_backup` waits for its next slot at 02:00. The last run wrote "
                    "`backups/shop-control.dump` and checked it.\nTo run it now:\n```\nt3 loops run db_backup\n```"
                ),
            ),
        ),
    ),
    (4, "Can you also look at the slow category page?", ()),
)


def seed_showcase() -> None:
    now = timezone.now()
    _sign_in_as_alex()
    seed_default_loops_and_prompts()
    seed_default_presets_and_schedules()
    ensure_loop_timers()
    _loops_have_run(now)
    tickets = _tickets(now)
    _work(tickets, now)
    _pulls(tickets)
    _merges(now)
    _cards(tickets, now)
    _talk(now)
    _findings()
    LoopLease.objects.create(name=T3_MASTER_SLOT, session_id="worker-1", lease_expires_at=now + timedelta(days=1))
    WorkerGeneration.objects.create(
        sha="5c1f0d9e" * 5,
        image="teatree:5c1f0d9e",
        state=WorkerGeneration.State.RETIRED,
        started_at=now - timedelta(days=2),
        drain_requested_at=now - timedelta(hours=20),
        retired_at=now - timedelta(hours=20) + timedelta(minutes=4),
    )


def _sign_in_as_alex() -> None:
    user = visual_qa_operator()
    get_user_model().objects.filter(pk=user.pk).update(first_name="Alex")
    OperatorIdentity.objects.create(user=user, platform="github", handle="alex")
    Operator.objects.create(gitlab_handle="alex", role="admin", user=user)


#: Of six loops, the one shown as never having run.
NEVER_RUN = 5


def _loops_have_run(now: datetime) -> None:
    for number, loop in enumerate(Loop.objects.order_by("name")):
        if number % 6 == NEVER_RUN:
            continue
        ago = min(timedelta(seconds=loop.delay_seconds or 3600) * 0.6, timedelta(hours=9))
        Loop.objects.filter(pk=loop.pk).update(last_run_at=now - ago)
    Loop.objects.filter(name="news").update(enabled=False, override_reason="We read the news ourselves this month")


def _tickets(now: datetime) -> dict[int, Ticket]:
    tickets = {}
    path = [
        _STATE.NOT_STARTED,
        _STATE.SCOPED,
        _STATE.WORK_STARTED,
        _STATE.PLAN_RECORDED,
        _STATE.CODED,
        _STATE.TESTED,
        _STATE.PR_OPENED,
    ]
    path += [_STATE.REVIEW_REQUESTED, _STATE.MERGED]
    for number, title, state in _TICKETS:
        ticket = TicketFactory(
            state=state,
            short_description=title,
            issue_url=f"{SHOP}/issues/{number}",
            issue_number=str(number),
            extra={FORGE_READ_KEY: now.isoformat()},
        )
        for step, (source, target) in enumerate(pairwise(path[: path.index(state) + 1])):
            row = TicketTransitionFactory(ticket=ticket, from_state=source, to_state=target)
            TicketTransition.objects.filter(pk=row.pk).update(created_at=now - timedelta(hours=9 - step))
        tickets[number] = ticket
    return tickets


def _work(tickets: dict[int, Ticket], now: datetime) -> None:
    for number, phase, exit_code, error, minutes in _FINISHED:
        task = _task(tickets[number], phase, Task.Status.FAILED if exit_code else Task.Status.COMPLETED)
        ended = now - timedelta(minutes=9 * number % 97 + 20)
        _attempt(task, ended - timedelta(minutes=minutes), ended_at=ended, exit_code=exit_code, error=error)
    for number, phase in _WAITING:
        _task(tickets[number], phase, Task.Status.PENDING)
    for number, phase, minutes in _RUNNING:
        started = now - timedelta(minutes=minutes)
        task = _task(tickets[number], phase, Task.Status.CLAIMED)
        Task.objects.filter(pk=task.pk).update(
            claimed_at=started, admitted_at=started, lease_expires_at=now + timedelta(hours=8), claimed_by="worker-1"
        )
        if minutes > 1:
            _attempt(task, started + timedelta(seconds=5))


def _task(ticket: Ticket, phase: str, status: str) -> Task:
    return TaskFactory(ticket=ticket, session=SessionFactory(ticket=ticket, agent_id=phase), phase=phase, status=status)


def _attempt(task: Task, started: datetime, **fields: object) -> None:
    session = f"{task.pk:08d}-5b1e-4c7a-9f02-3d6a8e4b7c11"
    attempt = TaskAttemptFactory(
        task=task,
        model="claude-opus-4-8",
        agent_session_id=session,
        lane=TaskAttempt.Lane.SUBSCRIPTION,
        reasoning_effort="high",
        skills_loaded=["t3:code", "t3:test", "ac-django"],
        cost_usd=0.4213,
        num_turns=18,
        input_tokens=41_200,
        output_tokens=6_300,
        **{"exit_code": None, **fields},
    )
    TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=started)
    _transcript(session, task)


def _transcript(session: str, task: Task) -> None:
    folder = Path.home() / ".claude" / "projects" / "acme-shop"
    if not os.environ.get("T3_VISUAL_QA_PORT") or not Path.home().is_relative_to(os.environ["XDG_DATA_HOME"]):
        return
    folder.mkdir(parents=True, exist_ok=True)
    said = (
        ("user", f"Work on: {task.ticket.short_description}."),
        ("assistant", "I read the ticket and the code around it. The change belongs in `shop/basket.py`."),
        ("assistant", "I wrote a failing test first: it shows what the shop does wrong today."),
        ("assistant", "The test passes now. Next I run the tests that use the same code."),
    )
    lines = [json.dumps({"type": who, "message": {"content": text}}) for who, text in said]
    (folder / f"{session}.jsonl").write_text("\n".join(lines), encoding="utf-8")


def _pulls(tickets: dict[int, Ticket]) -> None:
    now = datetime.now(UTC)
    entries = []
    for number, title, reason, ci, approvals, days in _PULLS:
        url = f"{SHOP}/pull/{number}"
        entries.append(
            PrInventoryEntry(
                url=url,
                repo="acme/shop",
                iid=number,
                title=title,
                created_at=(now - timedelta(days=days, hours=3)).isoformat(),
                updated_at=(now - timedelta(minutes=7 * number % 50 + 4)).isoformat(),
                next_task=_NEXT_TASK[reason],
                decision="skip",
                ci=ci,
                approvals=approvals,
                threads="none open",
                draft=reason == "ci_pending",
                reason=reason,
                author="teatree-bot",
                owned=True,
            )
        )
        if ticket := tickets.get(number - 100):
            PullRequestFactory(ticket=ticket, url=url, repo="acme/shop", iid=str(number), state=PullRequest.State.OPEN)
    write_inventory("t3-teatree", entries)


def _merges(now: datetime) -> None:
    for number, hours, title in (
        (188, 5, "Order mails arrive within a minute"),
        (191, 27, "The basket keeps its products for a week"),
        (195, 3, "Prices show the tax of the customer's country"),
    ):
        ticket = merged_ticket(number, merged_ago=timedelta(hours=hours))
        Ticket.objects.filter(pk=ticket.pk).update(short_description=title)
        ticket.refresh_from_db()
        start = now - timedelta(hours=hours + 6)
        for source, target, offset in (
            (_STATE.NOT_STARTED, _STATE.WORK_STARTED, 0),
            (_STATE.WORK_STARTED, _STATE.PR_OPENED, 3),
        ):
            row = TicketTransitionFactory(ticket=ticket, from_state=source, to_state=target)
            TicketTransition.objects.filter(pk=row.pk).update(created_at=start + timedelta(hours=offset))
        task = _task(ticket, "coding", Task.Status.COMPLETED)
        Task.objects.filter(pk=task.pk).update(created_at=start, admitted_at=start)
        _attempt(task, start, ended_at=start + timedelta(hours=2), exit_code=0)


def _cards(tickets: dict[int, Ticket], now: datetime) -> None:
    cards = (
        (
            "Should guests see the delivery date before they give an address?",
            101,
            AdminDecision.PRODUCT_SCOPE,
            "The date depends on the country, and the ticket does not say which one to assume.",
            ("The order page has no country before the address step.", "Nine of ten orders go to Austria."),
            (
                CardOption(
                    "Show it for Austria",
                    "Guests see a date at once, and it changes with their address.",
                    recommended=True,
                ),
                CardOption("Show it after the address", "The order page stays as it is until the address is known."),
            ),
            42,
        ),
        (
            "May the payment library move to its new major version?",
            108,
            AdminDecision.IRREVERSIBLE,
            "The old version gets no fixes after January, and the new one changes how refunds are stored.",
            ("All payment tests pass with the new version.", "Old refunds cannot be read by the old version again."),
            (
                CardOption(
                    "Move now", "The change ships today and refunds are stored in the new form.", recommended=True
                ),
                CardOption("Wait for January", "The old version stays and TeaTree asks again in January."),
            ),
            8,
        ),
    )
    for question, number, decision, why, checked, options, minutes in cards:
        ticket = tickets[number]
        parked = _task(ticket, "coding", Task.Status.COMPLETED)
        card = QuestionCard(
            decision=decision,
            checked=checked,
            blocker="Only a person can decide this.",
            why=why,
            options=options,
            about=CardSubject.issue(ticket.issue_url, ticket.short_description),
        )
        row = DeferredQuestion.record(
            question,
            card=card,
            options_json=json.dumps([option.as_dict() for option in options]),
            parked_task=parked,
            dedupe_marker=f"architecture:showcase-{number}",
        )
        DeferredQuestion.objects.filter(pk=row.pk).update(
            created_at=now - timedelta(minutes=minutes), audience=DeferredQuestion.Audience.ADMIN_QUESTION
        )
    for question, answer in (("Which test shop may the browser tests use?", "The staging shop"),):
        row = DeferredQuestion.record(question, parked_task=_task(tickets[104], "testing", Task.Status.COMPLETED))
        DeferredQuestion.objects.filter(pk=row.pk).update(answered_at=now, answer_text=answer)


def _talk(now: datetime) -> None:
    def stamp(moment: datetime) -> str:
        return f"{moment.timestamp():.6f}"

    for minutes, opening, replies in _TALK:
        began = now - timedelta(minutes=minutes)
        _say(opening, stamp(began))
        for after, who, text in replies:
            moment = stamp(began + timedelta(minutes=after))
            if who:
                _say(text, moment, thread=stamp(began))
            else:
                DashboardPost.objects.create(ts=moment, thread_ts=stamp(began), text=text)


def _say(text: str, ts: str, thread: str = "") -> None:
    PendingChatInjection.objects.create(
        overlay=resolved_overlay_name(None),
        channel=DASHBOARD_CHANNEL,
        slack_ts=ts,
        text=text,
        thread_ts=thread,
        user_id=PERSON,
    )


def _findings() -> None:
    KnownIssue.objects.create(
        fingerprint="showcase-ci",
        severity=KnownIssue.Severity.ERROR,
        summary="The checks of acme/shop have been red on main for three hours",
        source=KnownIssue.Source.MANUAL,
        evidence_url=f"{SHOP}/actions",
    )
    KnownIssue.objects.create(
        fingerprint="showcase-disk",
        severity=KnownIssue.Severity.WARNING,
        summary="The disk of the test machine is 86% full",
        source=KnownIssue.Source.MANUAL,
    )
