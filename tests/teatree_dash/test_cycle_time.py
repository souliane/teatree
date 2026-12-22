"""The cycle-time page shows where the time of the last merged pull requests went, and the open pull request ages."""

import re
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from django.db.models.signals import post_save
from django.urls import reverse
from django.utils import timezone

from teatree.core.cycle_time import build_merge_wait_breakdowns
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.models.transition import TicketTransition
from teatree.core.signals import _auto_enqueue_task
from teatree.dash.cycle_time import (
    DEFAULT_WINDOW_DAYS,
    MAX_WINDOW_DAYS,
    build_cycle_time_view,
    build_merge_summary,
    clamp_window_days,
)
from teatree.dash.views.base import NAV_ITEMS
from tests.factories import PullRequestFactory
from tests.merged_ticket_fixtures import merged_ticket
from tests.teatree_dash.ac_markup import badges
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

State = Ticket.State
MINUTE = 60.0
_LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}


def ticket_taking(
    *,
    minutes: float,
    ago_hours: float = 1.0,
    phase_cost: float | None = None,
    admitted: bool = True,
) -> Ticket:
    """A ticket whose `planned -> coded` span lasted *minutes*, finishing *ago_hours* ago."""
    ticket = Ticket.objects.create(state=State.CODED)
    left = timezone.now() - timedelta(hours=ago_hours)
    entered = left - timedelta(minutes=minutes)
    for source, target, stamp in (
        (State.WORK_STARTED, State.PLAN_RECORDED, entered),
        (State.PLAN_RECORDED, State.CODED, left),
    ):
        row = TicketTransition.objects.create(ticket=ticket, from_state=source, to_state=target)
        TicketTransition.objects.filter(pk=row.pk).update(created_at=stamp)
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, overlay="t3-teatree"),
        phase="coding",
    )
    if admitted:
        Task.objects.filter(pk=task.pk).update(admitted_at=entered + timedelta(minutes=minutes / 4))
    TaskAttempt.objects.create(
        task=task,
        exit_code=0,
        ended_at=left,
        cost_usd=phase_cost,
        cost_is_estimated=True,
    )
    return ticket


def started_pull_request(*, hours_ago: float, state: str = PullRequest.State.OPEN) -> PullRequest:
    ticket = Ticket.objects.create()
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, overlay="t3-teatree"),
        phase="coding",
    )
    Task.objects.filter(pk=task.pk).update(admitted_at=timezone.now() - timedelta(hours=hours_ago))
    return PullRequestFactory.create(ticket=ticket, state=state)


class WindowClampTestCase(TestCase):
    def test_an_unreadable_window_falls_back_to_the_default(self) -> None:
        assert clamp_window_days("not-a-number") == DEFAULT_WINDOW_DAYS

    def test_an_oversized_window_is_capped(self) -> None:
        assert clamp_window_days("9000") == MAX_WINDOW_DAYS

    def test_a_zero_window_is_raised_to_one_day(self) -> None:
        assert clamp_window_days("0") == 1


class MergeWaitDisplayTestCase(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.test/issues/5313", state=State.MERGED)
        PullRequest.objects.create(
            ticket=ticket,
            url="https://example.test/pull/5313",
            repo="example/repo",
            iid="5313",
            state=PullRequest.State.MERGED,
        )
        start = timezone.now() - timedelta(hours=2)
        for source, target, stamp in (
            (State.NOT_STARTED, State.WORK_STARTED, start),
            (State.WORK_STARTED, State.PR_OPENED, start + timedelta(hours=1)),
            (State.PR_OPENED, State.MERGED, start + timedelta(minutes=90)),
        ):
            row = TicketTransition.objects.create(ticket=ticket, from_state=source, to_state=target)
            TicketTransition.objects.filter(pk=row.pk).update(created_at=stamp)
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, overlay="t3-teatree"),
            phase="coding",
            status=Task.Status.COMPLETED,
        )
        Task.objects.filter(pk=task.pk).update(created_at=start, admitted_at=start)
        TaskAttempt.objects.create(task=task, ended_at=start + timedelta(hours=1))

    def _merge_cards(self) -> list[str]:
        response = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK)
        assert response.status_code == 200
        section = response.content.decode().split('id="merge-waits"', 1)[1].split('id="open-ages"', 1)[0]
        merged = r'<li data-test="merge-card"[^>]*>(.*?)</li>'
        return re.findall(merged, section, re.DOTALL)

    @staticmethod
    def _pairs(card: str) -> list[tuple[str, str]]:
        def flat(fragment: str) -> str:
            return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", "", fragment)).strip()

        return [
            (flat(label), flat(value))
            for label, value in re.findall(r"<dt>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", card, re.DOTALL)
        ]

    @staticmethod
    def _badges(fragment: str) -> list[tuple[str, str, str, str]]:
        """Every badge of a card as (label, value, tone, title)."""
        return badges(fragment)

    def test_each_merge_is_a_card_with_only_its_non_empty_time_split(self) -> None:
        response = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK)
        content = response.content.decode()
        assert "the last 10 merged pull requests" in content
        [card] = self._merge_cards()
        assert 'href="https://example.test/pull/5313"' in card
        assert "Took 1h 30m. The longest wait began " in card
        assert ": waiting for a review, 30m." in card
        assert self._pairs(card) == [("Agents working", "1h"), ("Waiting for a review", "30m")]
        assert self._badges(card) == [("Made by hand", "1", "neutral", "Tasks that were probably created by hand")]
        assert "Scorecard" not in card
        assert "Waiting for a free agent" not in card
        assert "a few of these are none" in content
        assert "are not recorded yet" in content

    def test_the_hours_of_all_measured_merges_are_summed_by_what_they_went_into(self) -> None:
        merged_ticket(5314, merged_ago=timedelta(minutes=10))

        assert build_cycle_time_view().hours_by_part == (("Agents working", 1.0), ("Waiting for a review", 0.5))

    def _store_scorecard(self, stored: dict[str, object]) -> None:
        ticket = Ticket.objects.get(issue_url="https://example.test/issues/5313")
        Ticket.objects.filter(pk=ticket.pk).update(extra={"mr_scorecards": {"https://example.test/pull/5313": stored}})

    def test_a_stored_scorecard_line_without_badges_renders_as_plain_text(self) -> None:
        self._store_scorecard({"line": "4/5: one review round"})
        [card] = self._merge_cards()
        assert re.search(r"<p>\s*4/5: one review round\s*</p>", card)
        assert "Scorecard" not in dict(self._pairs(card))
        assert self._badges(card.split("4/5: one review round", 1)[1]) == []

    def test_a_stored_scorecard_with_badges_renders_each_measure_as_a_badge_and_not_as_a_sentence(self) -> None:
        sentence = "Scorecard MR example!5313: push to merge 2.5 h (a long sentence nobody should read again)"
        self._store_scorecard(
            {
                "line": sentence,
                "badges": [
                    [{"label": "push to merge", "value": "2.5 h", "tone": "strong"}],
                    [
                        {"label": "factory", "value": "1.7 h", "tone": "neutral"},
                        {"label": "own infra", "value": "0.0 h", "tone": "muted"},
                    ],
                    [
                        {"label": "CI-red heads", "value": "0", "tone": "good"},
                        {"label": "fix rounds", "value": "2", "tone": "warn"},
                        {"label": "chain artifacts by hand", "value": "1", "tone": "danger"},
                        {
                            "label": "cleared to merged",
                            "value": "n/a",
                            "tone": "muted",
                            "title": "merged outside the keystone",
                        },
                    ],
                ],
            }
        )
        [card] = self._merge_cards()
        assert sentence not in card
        assert "a long sentence" not in card
        assert self._badges(card)[1:] == [
            ("push to merge", "2.5 h", "neutral", ""),
            ("factory", "1.7 h", "neutral", ""),
            ("own infra", "0.0 h", "neutral", ""),
            ("CI-red heads", "0", "ok", ""),
            ("fix rounds", "2", "warn", ""),
            ("chain artifacts by hand", "1", "danger", ""),
            ("cleared to merged", "n/a", "neutral", "merged outside the keystone"),
        ]
        assert card.split('aria-label="Scorecard"', 1)[1].split("</div>", 1)[0].count("<p ") == 3

    def test_a_badge_cannot_choose_its_own_class_or_markup(self) -> None:
        self._store_scorecard(
            {
                "line": "kept as the fallback",
                "badges": [[{"label": "<b>x</b>", "value": "1", "tone": 'good" onclick="x', "title": '"><i>'}]],
            }
        )
        [card] = self._merge_cards()
        assert ("&lt;b&gt;x&lt;/b&gt;", "1", "neutral", "&quot;&gt;&lt;i&gt;") in self._badges(card)
        assert "<b>x</b>" not in card
        assert "onclick" not in card

    def test_stored_badges_that_cannot_be_read_fall_back_to_the_line(self) -> None:
        self._store_scorecard({"line": "the line", "badges": "not a list"})
        [card] = self._merge_cards()
        assert "the line" in card
        self._store_scorecard({"line": "the other line", "badges": [["not a badge", {"label": "only a label"}]]})
        [card] = self._merge_cards()
        assert "the other line" in card

    def test_two_merges_are_two_cards_newest_first_each_linking_its_own_pull_request(self) -> None:
        merged_ticket(5314, merged_ago=timedelta(minutes=10))
        newer, older = self._merge_cards()
        assert 'href="https://example.test/pull/5314"' in newer
        assert 'href="https://example.test/pull/5313"' in older
        assert "Not measured: when its tasks could start was not recorded." in newer
        assert "Not measured" not in older

    def test_board_links_to_the_wait_breakdown(self) -> None:
        response = self.client.get(reverse("dash:board"), **_LOOPBACK)
        assert response.status_code == 200
        content = response.content.decode()
        assert "How fast it goes" in content
        assert f'href="{reverse("dash:cycle_time")}#merge-waits">See where the time went</a>' in content
        assert "In the last merged pull request, agents worked 67% of the time." in content
        assert "The longest wait was: waiting for a review." in content

    def test_the_lifecycle_board_does_not_repeat_the_speed_summary(self) -> None:
        body = self.client.get(reverse("dash:board_lifecycle"), **_LOOPBACK).content.decode()
        assert "How fast it goes" not in body

    def test_board_has_no_undefined_intervention_rate_without_merges(self) -> None:
        TicketTransition.objects.filter(to_state=State.MERGED).delete()
        body = self.client.get(reverse("dash:board"), **_LOOPBACK).content.decode()
        assert "Once a pull request is merged" in body
        assert "agents worked" not in body

    def test_merge_summary_uses_reliable_time_splits_and_all_recorded_actions(self) -> None:
        base = build_merge_wait_breakdowns()[0]
        unmeasured = replace(
            base,
            measured=False,
            work_seconds=0,
            hand_cancels=4,
            inferred_hand_tasks=10,
            wait_seconds={**base.wait_seconds, "human": 1000 * MINUTE},
        )
        incomplete = replace(
            base,
            parks_retained=False,
            elapsed_seconds=1000 * MINUTE,
            work_seconds=500 * MINUTE,
            hand_cancels=2,
            inferred_hand_tasks=4,
            wait_seconds={**base.wait_seconds, "human": 1000 * MINUTE},
        )
        summary = build_merge_summary((base, unmeasured, incomplete))
        assert summary.merged_count == 3
        assert summary.working_share == "67%"
        assert summary.top_wait == "Waiting for a review"
        assert summary.interventions_per_merge == "2.0"
        assert summary.inferred_hand_tasks_per_merge == "5.0"

    def test_unmeasured_merge_and_incomplete_park_history_are_labelled(self) -> None:
        task = Task.objects.get(ticket__issue_url="https://example.test/issues/5313")
        Task.objects.filter(pk=task.pk).update(admitted_at=None)
        [card] = self._merge_cards()
        assert "Not measured: when its tasks could start was not recorded." in card
        Task.objects.filter(pk=task.pk).update(admitted_at=timezone.now() - timedelta(days=8))
        [card] = self._merge_cards()
        assert "Pauses for a usage limit are missing here." in card

    def test_an_unmeasured_card_shows_one_line_and_keeps_the_recorded_actions(self) -> None:
        task = Task.objects.get(ticket__issue_url="https://example.test/issues/5313")
        Task.objects.filter(pk=task.pk).update(admitted_at=None)
        [card] = self._merge_cards()
        assert card.count("Not measured") == 1
        assert "ook " not in card.split("<p", 1)[1].split("</p>", 1)[0]
        assert 'href="https://example.test/pull/5313"' in card
        assert self._pairs(card) == []
        assert self._badges(card) == [("Made by hand", "1", "neutral", "Tasks that were probably created by hand")]

    def test_intervention_line_separates_recorded_and_inferred_actions(self) -> None:
        task = Task.objects.get(ticket__issue_url="https://example.test/issues/5313")
        TaskAttempt.objects.create(
            task=task,
            ended_at=build_merge_wait_breakdowns()[0].merged_at - timedelta(minutes=1),
            result={"cancel_source": "owner"},
        )
        Task.objects.create(ticket=task.ticket, session=task.session, phase="shipping")
        body = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK).content.decode()
        assert "people cancelled at least 1.0 runs and created about 2.0 tasks by hand" in body


def _open_row(body: str, url: str) -> str:
    [row] = re.findall(rf'<li [^>]*data-pull-request="{re.escape(url)}">(.*?)</li>', body, re.DOTALL)
    return row


class CycleTimePageTestCase(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = ticket_taking(minutes=85, phase_cost=1.5)

    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def test_the_page_is_in_the_nav(self) -> None:
        assert ("dash:cycle_time", "Cycle time") in NAV_ITEMS

    def test_phase_gap_signal_shows_a_thirty_hour_wait_beside_pull_request_time(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket, overlay="t3-teatree")
        prior = Task.objects.create(ticket=ticket, session=session, phase="planning")
        next_task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        end = timezone.now() - timedelta(hours=30)
        Task.objects.filter(pk=prior.pk).update(created_at=end - timedelta(hours=2), status=Task.Status.COMPLETED)
        Task.objects.filter(pk=next_task.pk).update(created_at=end + timedelta(minutes=1))
        TaskAttempt.objects.create(task=prior, ended_at=end, exit_code=0)

        body = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK).content.decode()

        assert "Break between two steps" in body
        assert "half are shorter; the longest was 30h" in body

    def test_the_flow_band_shows_the_merged_median_and_open_ages_oldest_first(self) -> None:
        for hours in (1, 2, 100):
            merged = started_pull_request(hours_ago=hours, state=PullRequest.State.MERGED)
            TicketTransition.objects.create(
                ticket=merged.ticket, from_state=State.REVIEW_REQUESTED, to_state=State.MERGED
            )
        young = started_pull_request(hours_ago=5)
        old = started_pull_request(hours_ago=80)

        body = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK).content.decode()

        assert "<h1>Half of the pull requests are merged within 2h</h1>" in body
        assert "3 merged in the last 7 days" in body
        assert body.index(old.url) < body.index(young.url)
        old_row, young_row = _open_row(body, old.url), _open_row(body, young.url)
        assert "<span>80h</span>" in old_row
        assert badges(old_row) == [("Open for long", "", "warn", "More than 72 hours")]
        assert "<span>5h</span>" in young_row
        assert badges(young_row) == []

    def test_the_flow_band_shows_empty_open_and_unmeasured_median_states(self) -> None:
        body = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK).content.decode()

        assert "<h1>How long work takes</h1>" in body
        assert "No pull request was merged in the last 7 days." in body
        assert 'class="stat-value"' not in body
        assert "No pull request is open." in body

    def test_an_open_pull_request_without_a_clock_is_labelled_unmeasured(self) -> None:
        row = PullRequestFactory(ticket=Ticket.objects.create())

        body = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK).content.decode()

        assert "<span>Age not known</span>" in _open_row(body, row.url)

    def test_stale_pull_request_chip_uses_the_threshold(self) -> None:
        started_pull_request(hours_ago=80)

        with patch("teatree.dash.cycle_time.OPEN_PR_RED_HOURS", 48.0):
            body = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK).content.decode()

        assert ("Open for long", "", "warn", "More than 48 hours") in badges(body)

    def test_the_window_the_address_names_is_marked_among_the_offered_ones(self) -> None:
        body = self.client.get(reverse("dash:cycle_time"), {"days": "14"}, **_LOOPBACK).content.decode()

        offered = re.findall(r'<a href="\?days=(\d+)"( aria-current="page")?>', body)
        assert offered == [("7", ""), ("14", ' aria-current="page"'), ("30", ""), ("90", "")]

    def test_the_panels_the_admins_removed_are_not_on_the_page(self) -> None:
        body = self.client.get(reverse("dash:cycle_time"), **_LOOPBACK).content.decode()

        assert "the last 10 merged pull requests" in body
        for heading in ("<h2>Per transition</h2>", "<h2>Trend</h2>", "<h2>Per ticket</h2>"):
            assert heading not in body
        assert 'class="chart-bar"' not in body

    def test_the_requested_window_is_honoured(self) -> None:
        response = self.client.get(reverse("dash:cycle_time"), {"days": "3"}, **_LOOPBACK)
        assert response.context["view"].window_days == 3

    def test_an_out_of_range_window_does_not_500(self) -> None:
        response = self.client.get(reverse("dash:cycle_time"), {"days": "-4"}, **_LOOPBACK)
        assert response.status_code == 200
        assert response.context["view"].window_days == 1
