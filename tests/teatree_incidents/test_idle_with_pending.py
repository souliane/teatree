"""An idle factory holding tasks back for more than fifteen minutes raises one owner card naming why they wait."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from teatree.agents.usage_window import LimitSignal, park_or_rotate_on_limit
from teatree.core.admission.measured_admission import Decision
from teatree.core.factory.stuck_ticket_halt import record_ticket_halt
from teatree.core.mode_resolution import owner_voice_forbidden
from teatree.core.modelkit.dm_channel_policy import DmChannel, classify
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import (
    LIMIT_PARKED_PREFIX,
    OPERATOR_PAUSED_PREFIX,
    ModeOverride,
    OperatorIdentity,
    PullRequest,
    Session,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.core.models.usage_window_state import (
    ADMISSION_HELD_PREFIX,
    CHECKOUT_PARKED_PREFIX,
    REVIEW_HELD_PREFIX,
    WINDOW_HELD_PREFIX,
)
from teatree.core.notify import NotifyKind
from teatree.core.notify_payload import format_notification, maybe_linkify
from teatree.core.owner_dm import admin_post_contract
from teatree.core.owner_dm.admin_post_contract import AdminMessage
from teatree.incidents.idle_with_pending import IdleWithPendingScanner
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from teatree.loop.scanners.base import ScanSignal
from teatree.loops.dispatch.loop import MINI_LOOP as DISPATCH
from teatree.loops.preset_seed import seed_default_presets_and_schedules

pytestmark = pytest.mark.django_db


def _fence(path: str) -> str:
    return (
        f"{CHECKOUT_PARKED_PREFIX}checkout {path} process table unavailable: containerised with no host process table"
    )


def _task(*, minutes_ago: int = 40, **fields: object) -> Task:
    number = Ticket.objects.count() + 1
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        issue_url=f"https://gitlab.com/acme/factory/-/issues/{number}",
        short_description=f"Export the widget report for team {number}",
    )
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding", **fields)
    Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(minutes=minutes_ago))
    return task


def _attempt(task: Task, error: str, *, minutes_ago: int = 0) -> None:
    TaskAttempt.objects.create(
        task=task, ended_at=timezone.now() - timedelta(minutes=minutes_ago), exit_code=0, error=error
    )


def _parked(reason: str, *, minutes_ago: int = 40) -> Task:
    task = _task(minutes_ago=minutes_ago, not_before=timezone.now() + timedelta(minutes=30))
    _attempt(task, reason)
    return task


def _claimed(count: int, *, lease_left: timedelta) -> None:
    for _ in range(count):
        _task(status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + lease_left)


def _scan(seats: int = 10, *, hold: bool = False) -> tuple[list[ScanSignal], MagicMock]:
    with (
        patch(
            "teatree.incidents.idle_with_pending.headless_capacity",
            return_value=Decision(seats, "headroom", seats, hold=hold, inputs={}),
        ),
        patch("teatree.incidents.idle_with_pending.notify_user") as notify,
    ):
        return IdleWithPendingScanner().scan(), notify


def _three_fence_parks() -> list[Task]:
    return [_parked(_fence(f"/w/{n}")) for n in range(3)]


class TestIdleWithPending:
    def test_three_fence_parks_on_an_idle_worker_raise_one_card_grouping_them_by_reason(self) -> None:
        _three_fence_parks()

        signals, notify = _scan()

        assert len(signals) == 1
        notify.assert_called_once()
        text = notify.call_args.args[0]
        assert "3 tasks" in text
        assert text.count("waits for its checkout") == 3
        for task in Task.objects.filter(status=Task.Status.PENDING).select_related("ticket"):
            assert f"<{task.ticket.issue_url}|{task.ticket.short_description}>" in text
        assert admin_post_contract.problems(AdminMessage(channel="C0ADMIN", text=text)) == []

    @pytest.mark.parametrize(
        ("issue_url", "pr_urls", "title", "link"),
        [
            pytest.param(
                "",
                ["https://gitlab.com/acme/client/-/merge_requests/65"],
                "Show the delivery date on the order page",
                "https://gitlab.com/acme/client/-/merge_requests/65",
                id="no-issue-address-links-its-merge-request",
            ),
            pytest.param(
                "dogfood-smoke://run/2",
                ["https://github.com/example/widgets/pull/62", "", "local-only"],
                "Publish the results",
                "https://github.com/example/widgets/pull/62",
                id="local-issue-and-stale-record-do-not-hide-the-working-link",
            ),
            pytest.param(
                "https://gitlab.com/acme/client/-/issues/118",
                [],
                "client#12 delivery date",
                "https://gitlab.com/acme/client/-/issues/118",
                id="a-title-naming-a-reference-is-still-sent-linked",
            ),
        ],
    )
    def test_the_alert_as_sent_passes_the_rules_for_an_admins_message(
        self, issue_url: str, pr_urls: list[str], title: str, link: str
    ) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree", issue_url=issue_url, short_description=title, extra={"pr_urls": pr_urls}
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(minutes=40))

        _, notify = _scan()

        sent = format_notification(maybe_linkify(notify.call_args.args[0]), NotifyKind.INFO)
        assert admin_post_contract.problems(AdminMessage(channel="C0ADMIN", text=sent)) == []
        assert f"<{link}|" in sent

    @pytest.mark.parametrize(
        ("recorded", "label"),
        [
            pytest.param(
                {"title": "Show the widget totals (https://github.com/example/widgets/issues/9)"},
                "Show the widget totals",
                id="the-recorded-title-without-its-trailing-link",
            ),
            pytest.param({}, "pull request 61 of widgets", id="no-title-anywhere-names-the-request-and-its-repository"),
        ],
    )
    def test_an_untitled_ticket_is_named_by_its_pull_request(self, recorded: dict[str, str], label: str) -> None:
        task = _parked(_fence("/w/reports"))
        url = "https://github.com/example/widgets/pull/61"
        Ticket.objects.filter(pk=task.ticket_id).update(
            issue_url="", short_description="", extra={"pr_urls": [url], "prs": {url: recorded}}
        )

        _, notify = _scan()

        sent = format_notification(maybe_linkify(notify.call_args.args[0]), NotifyKind.INFO)
        assert f"<{url}|{label}>" in sent
        assert "no readable title" not in sent
        assert admin_post_contract.problems(AdminMessage(channel="C0ADMIN", text=sent)) == []

    def test_wait_with_only_a_recorded_pull_request_links_to_it(self) -> None:
        task = _parked(_fence("/w/reports"))
        Ticket.objects.filter(pk=task.ticket_id).update(issue_url="")
        pr = PullRequest.objects.create(
            ticket=task.ticket, url="https://github.com/example/widgets/pull/61", repo="example/widgets", iid="61"
        )

        _, notify = _scan()

        assert f"<{pr.url}|" in notify.call_args.args[0]

    def test_unlinked_wait_is_counted_with_its_reason_without_printing_a_bare_ticket_title(self) -> None:
        linked, unlinked = (_parked(_fence("/w/reports")) for _ in range(2))
        Ticket.objects.filter(pk=unlinked.ticket_id).update(issue_url="", short_description="Local scratch run")

        signals, notify = _scan()

        text = notify.call_args.args[0]
        assert "2 tasks" in text
        assert linked.ticket.issue_url in text
        assert "Local scratch run" not in text
        assert "no issue or merge request link" in text
        assert text.count("waits for its checkout") == 2
        assert set(signals[0].payload["tasks"]) == {linked.pk, unlinked.pk}

    def test_the_card_key_is_the_oldest_waiting_task_and_the_hour(self) -> None:
        oldest = _three_fence_parks()[0]

        _, notify = _scan()

        assert (
            notify.call_args.kwargs["idempotency_key"] == f"idle-with-pending:{oldest.pk}:{timezone.now():%Y-%m-%dT%H}"
        )

    def test_the_card_interrupts_the_owner_rather_than_waiting_in_the_digest(self) -> None:
        key = f"idle-with-pending:7:{timezone.now():%Y-%m-%dT%H}"

        assert classify(audience=NotifyAudience.ADMIN_ESCALATION, idempotency_key=key) == DmChannel.PUSH

    def test_no_card_while_live_claims_fill_half_the_seats(self) -> None:
        _three_fence_parks()
        _claimed(5, lease_left=timedelta(minutes=5))

        signals, notify = _scan(seats=10)

        assert signals == []
        notify.assert_not_called()

    @pytest.mark.parametrize(
        ("seated", "hold", "card"),
        [
            pytest.param(5, False, False, id="seated-rows-fill-half-the-seats"),
            pytest.param(0, True, False, id="the-measured-count-is-holding"),
            pytest.param(4, False, True, id="control-the-card-names-the-recorded-reason"),
        ],
    )
    def test_seated_rows_count_as_busy_and_a_holding_count_raises_no_card(
        self, seated: int, *, hold: bool, card: bool
    ) -> None:
        waiting = [_task() for _ in range(3)]
        for task in waiting:
            _attempt(task, f"{ADMISSION_HELD_PREFIX}measured seat unavailable (4); holding")
        for _ in range(seated):
            _task(minutes_ago=1, admitted_at=timezone.now())
        Task.objects.filter(pk__in=[task.pk for task in waiting]).update(admitted_at=None)

        signals, notify = _scan(seats=10, hold=hold)

        assert len(signals) == int(card)
        if card:
            assert notify.call_args.args[0].count("the factory has not admitted it to run") == 3
            assert "admission_held" not in notify.call_args.args[0]

    def test_claims_whose_lease_ran_out_do_not_count_as_busy(self) -> None:
        _three_fence_parks()
        _claimed(5, lease_left=-timedelta(minutes=5))

        signals, _ = _scan(seats=10)

        assert len(signals) == 1

    def test_no_card_for_tasks_waiting_under_fifteen_minutes(self) -> None:
        _parked(_fence("/w/1"), minutes_ago=5)

        signals, notify = _scan()

        assert signals == []
        notify.assert_not_called()

    def test_an_old_task_requeued_a_minute_ago_has_not_waited_long(self) -> None:
        task = _task(minutes_ago=600)
        _attempt(task, "the harness crashed", minutes_ago=1)

        signals, _ = _scan()

        assert signals == []

    def test_a_task_of_a_halted_ticket_drops_out_of_the_wait_count(self) -> None:
        held = f"{REVIEW_HELD_PREFIX}the review of acme/factory#7 waits because the checkout holds commits"
        halted, *counted = [_parked(held) for _ in range(3)]
        record_ticket_halt(halted.ticket, reason=held)

        signals, notify = _scan()

        assert signals[0].payload["tasks"] == [task.pk for task in counted]
        assert "2 tasks have waited" in notify.call_args.args[0]

    def test_tasks_the_operator_paused_raise_no_card(self) -> None:
        for _ in range(3):
            _parked(f"{OPERATOR_PAUSED_PREFIX}paused by the operator")

        signals, notify = _scan()

        assert signals == []
        notify.assert_not_called()

    def test_tasks_held_until_their_gateway_opens_raise_no_card(self) -> None:
        for _ in range(3):
            _parked(f"{WINDOW_HELD_PREFIX}run e2e for ticket 1 not before 2026-11-24T08:00+01:00")

        signals, notify = _scan()

        assert signals == []
        notify.assert_not_called()

    def test_no_card_while_a_rolling_deploy_drains_the_queue(self) -> None:
        _three_fence_parks()

        with patch("teatree.incidents.idle_with_pending.claim_admission_block_reason", return_value="deploy drain"):
            signals, _ = _scan()

        assert signals == []

    def test_a_limit_park_while_every_account_is_spent_is_a_real_outage_and_raises_no_card(self) -> None:
        _parked(f"{LIMIT_PARKED_PREFIX}all configured subscription accounts exhausted — auto-resume at reset")

        with patch("teatree.incidents.idle_with_pending.subscription_account_reads_healthy", return_value=False):
            signals, notify = _scan()

        assert signals == []
        notify.assert_not_called()

    def test_a_limit_park_while_an_account_reads_healthy_raises_the_card(self) -> None:
        _parked(f"{LIMIT_PARKED_PREFIX}admission: all_accounts_exhausted window on lane 'subscription' active")

        with patch("teatree.incidents.idle_with_pending.subscription_account_reads_healthy", return_value=True):
            signals, notify = _scan()

        assert len(signals) == 1
        assert "waits for a model usage window" in notify.call_args.args[0]
        assert "all_accounts_exhausted" not in notify.call_args.args[0]

    def test_a_park_on_the_own_logins_of_the_person_who_started_the_work_raises_no_card(self) -> None:
        alice = get_user_model().objects.create_user("alice", email="", password="unused")
        OperatorIdentity.objects.create(user=alice, platform="github", handle="alice")
        task = _task()
        task.ticket.record_requester("github:alice")
        throttled = LimitMatch(phrase="rate_limit_error", cause=LimitCause.RATE_LIMIT)
        with patch("teatree.agents.usage_window.notify_user"):
            park_or_rotate_on_limit(
                task, throttled, lane=TaskAttempt.Lane.SUBSCRIPTION, signal=LimitSignal(account="anthropic/alice/oauth")
            )

        with patch("teatree.incidents.idle_with_pending.subscription_account_reads_healthy", return_value=True):
            signals, notify = _scan()

        assert signals == []
        notify.assert_not_called()

    def test_the_card_is_built_on_the_dispatch_tick_while_the_owner_is_away(self) -> None:
        seed_default_presets_and_schedules()
        ModeOverride.objects.set_override("afk", reason="the owner is away")
        assert owner_voice_forbidden()

        jobs = DISPATCH.build_jobs()

        assert [job.overlay for job in jobs if isinstance(job.scanner, IdleWithPendingScanner)] == ["t3-teatree"]
