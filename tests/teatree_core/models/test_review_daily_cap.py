"""Daily automatic-review admission at the shared task mint."""

import logging
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import chain, repeat
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.agents.coordinator_stop import halt_coordinators
from teatree.config import get_effective_settings, review_cap
from teatree.config.settings import UserSettings
from teatree.core.backend_protocols import HEAD_SHA_UNREADABLE, DraftState
from teatree.core.modelkit.dispatch_origin import dispatch_origin_tag
from teatree.core.modelkit.task_failure_taxonomy import (
    CANCELLED_PREFIX,
    HEAD_SUPERSEDED_PREFIX,
    SUPERSEDED_PREFIX,
    FailureKind,
)
from teatree.core.models import (
    ConfigSetting,
    DeferredQuestion,
    ReviewRequestPost,
    ScannedBroadcast,
    Session,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.core.models.outbound_claim import OutboundClaim
from teatree.core.models.review_assignment import ReviewAssignment, ReviewIntent
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.send_audit import SendAudit
from teatree.core.models.task_cancel_source import record_cancel
from teatree.core.models.thread_binding import ThreadBinding
from teatree.core.models.ticket_dm_thread import TicketDmPost
from teatree.core.models.ticket_external_review import ReviewDeclined, schedule_external_review
from teatree.core.models.ticket_review_admission import (
    AUTOMATIC,
    ORIGIN_KEY,
    SKIP_HEAD_KEY,
    SKIP_REASON_KEY,
    SLOT_DAY_KEY,
    UNREADABLE_REASON,
    AdmissionFacts,
    _automatic_tickets_today,
    _owner_today,
    daily_slot_open,
    preread_admission_facts,
    read_admission_facts,
    review_admission_declined,
)
from teatree.core.models.usage_window_state import LIMIT_PARKED_PREFIX
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.mechanical import reviewer_task_orphaned
from teatree.loop.stuck_ticket_redispatch import redispatch_stuck_tickets
from teatree.types import RawAPIDict
from tests._declared_repos import declaring, entry
from tests._owner_aliases import register_owner_aliases

if TYPE_CHECKING:
    from teatree.loop.dispatch import ActionPayload

pytestmark = pytest.mark.django_db
_URL = "https://gitlab.example/org/app/-/merge_requests/"
_OWNER_ZONE = ZoneInfo("Europe/Berlin")


def _slack_ts(when: str) -> str:
    return f"{datetime.fromisoformat(when).timestamp():.6f}"


_FIRST_ASK = "2026-11-07 11:00:00+00:00"
_BEFORE_THE_STOP = "2026-11-07 11:30:00+00:00"
_AFTER_THE_STOP = "2026-11-07 12:20:00+00:00"
_A_YEAR_BEFORE = "2025-11-07 12:20:00+00:00"


@pytest.fixture(autouse=True)
def _the_owner_lives_east_of_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    """The day the cap counts is the owner's, so these cases sit either side of a midnight that is not UTC's."""
    monkeypatch.setattr("teatree.core.models.ticket_review_admission.owner_zone", lambda: _OWNER_ZONE)


@contextmanager
def freeze_time(value: str) -> Iterator[None]:
    now = datetime.fromisoformat(value)
    with (
        patch("django.utils.timezone.now", return_value=now),
        patch.object(Task._meta.get_field("created_at"), "_get_default", lambda: now),
    ):
        yield


class Forge:
    def __init__(self) -> None:
        self.logins: dict[str, tuple[str, ...] | None] = {}
        self.depths: list[int] = []
        self.failures: set[str] = set()
        self.state = "open"
        self.draft = DraftState.NOT_DRAFT
        self.notes: list[RawAPIDict] = []
        self.approved_by: list[str] = []
        self.activity_fails = False
        self.activity_reads = 0
        self.slack_fails = False
        self.messages: list[RawAPIDict] = [{"ts": "123.456", "text": "review request"}]
        self.user_id = "U_OWNER"
        self.thread_reads = 0
        self.author = "author"
        self.head = "a" * 40
        self.last_push: datetime | None = datetime(2026, 11, 6, 12, tzinfo=UTC)

    def _read(self) -> None:
        self.depths.append(len(connection.atomic_blocks))

    def current_user(self) -> str:
        return "factory-bot"

    def get_pr_open_state(self, *, pr_url: str) -> str:
        return self.state

    def get_pr_review_request_logins(self, *, pr_url: str, by_hand: bool = False) -> tuple[str, ...] | None:
        _ = by_hand
        self._read()
        if pr_url in self.failures:
            msg = "forge unavailable"
            raise RuntimeError(msg)
        return self.logins.get(pr_url, ())

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        self._read()
        return self.draft

    def get_pr_author(self, *, pr_url: str) -> str:
        self._read()
        return self.author

    def fetch_pr_last_push(self, *, slug: str, pr_id: int) -> datetime | None:
        self._read()
        return self.last_push

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        self._read()
        return self.head

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        self._read()
        self.activity_reads += 1
        if self.activity_fails:
            msg = "activity unreadable"
            raise RuntimeError(msg)
        return [*self.notes, *({"state": "APPROVED", "user": {"login": name}} for name in self.approved_by)]

    def get_messaging(self, overlay: object) -> "Forge":
        return self

    def is_human_user(self, user_id: str) -> bool:
        return user_id not in {"UINTEGRATION", "UAPPUSER"}

    def auth_test(self) -> RawAPIDict:
        return {"user_id": "U_BOT"}

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        self._read()
        self.thread_reads += 1
        if self.slack_fails:
            msg = "Slack unreadable"
            raise RuntimeError(msg)
        return self.messages

    def get_code_host_for_url(self, overlay: object, url: str) -> "Forge":
        return self


@pytest.fixture
def forge() -> Iterator[Forge]:
    host = Forge()
    with (
        freeze_time("2026-11-07 12:00:00+00:00"),
        patch("teatree.core.review.pr_open_state.get_backend_provider", return_value=host),
        patch("teatree.core.review.pr_open_state.get_overlay_for_ticket", return_value=object()),
    ):
        register_owner_aliases(*["owner", "other-owner"])
        yield host


def reviewer(number: int) -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", issue_url=f"{_URL}{number}", role=Ticket.Role.REVIEWER)


def mint(ticket: Ticket) -> Task:
    result = schedule_external_review(ticket)
    assert isinstance(result, Task), result
    return result


def fill() -> list[Ticket]:
    tickets = [reviewer(number) for number in range(1, 11)]
    for ticket in tickets:
        mint(ticket)
    return tickets


def finish(ticket: Ticket) -> None:
    Task.objects.filter(ticket=ticket).update(status=Task.Status.COMPLETED)


@contextmanager
def away_hours() -> Iterator[None]:
    with patch("teatree.core.review.pr_open_state.colleague_review_held_by_posture", return_value=True):
        yield


def store_verdict(ticket: Ticket, *, head: str) -> None:
    ReviewVerdict.objects.create(
        ticket=ticket,
        slug="org/app",
        pr_id=int(ticket.issue_url.rsplit("/", 1)[1]),
        reviewed_sha=head,
        verdict=ReviewVerdict.Verdict.HOLD,
        reviewer_identity="cold-reviewer-one",
        reviewer_identity_normalized="cold-reviewer-one",
        blast_class="logic",
        gh_verify_result="green",
    )


@pytest.mark.django_db(transaction=True)
class TestConcurrentReviewSlots:
    @pytest.mark.parametrize("earlier_wins", [True, False])
    def test_overlapping_asks_keep_the_message_after_the_stop(self, forge: Forge, *, earlier_wins: bool) -> None:
        ticket = reviewer(707)
        before = ReviewIntent(
            ticket.issue_url,
            "U_OWNER",
            "C",
            _slack_ts(_BEFORE_THE_STOP),
            "mention",
            ticket.overlay,
            verified_mention=True,
        )
        after = replace(before, slack_ts=_slack_ts(_AFTER_THE_STOP))
        ReviewAssignment.record(replace(before, slack_ts=_slack_ts(_FIRST_ASK)))
        record_cancel(mint(ticket), "the owner said stop", source="owner")
        winner, contender = (before, after) if earlier_wins else (after, before)
        writing = Event()

        def competing_ask() -> None:
            def observe(
                execute: Callable[[str, object, bool, object], object],
                sql: str,
                *args: *tuple[object, bool, object],
            ) -> object:
                if "teatree_review_assignment" in sql and ("UPDATE" in sql or "FOR UPDATE" in sql):
                    writing.set()
                return execute(sql, *args)

            try:
                with connection.execute_wrapper(observe):
                    ReviewAssignment.record(contender)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                ReviewAssignment.record(winner)
                future = pool.submit(competing_ask)
                assert writing.wait(timeout=10)
            future.result(timeout=10)

        assert ReviewAssignment.objects.get(mr_url=ticket.issue_url).slack_ts == after.slack_ts
        forge.head = "b" * 40
        mint(ticket)

    def test_a_second_ticket_cannot_take_a_final_slot_while_its_first_mint_commits(self, forge: Forge) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        first, second = reviewer(701), reviewer(702)
        competing = Event()

        def decide_second() -> bool:
            def observe(execute, sql, params, many, context):
                if "pg_advisory_xact_lock" in sql:
                    competing.set()
                return execute(sql, params, many, context)

            try:
                with connection.execute_wrapper(observe):
                    return review_admission_declined(second, AdmissionFacts())
            finally:
                competing.set()
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                mint(first)
                result = pool.submit(decide_second)
                assert competing.wait(timeout=10)
            assert result.result(timeout=10)

        second.refresh_from_db()
        assert second.extra[SKIP_REASON_KEY] == "daily cap 1 reached"


class TestDailyReviewCap:
    def test_ten_distinct_tickets_and_new_heads_share_the_daily_slots(self, forge: Forge) -> None:
        baseline = len(connection.atomic_blocks)
        tickets = fill()
        waiting = reviewer(11)
        sessions = Session.objects.count()
        assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
        waiting.refresh_from_db()
        assert waiting.extra["review_skip_day"] == "2026-11-07"
        assert waiting.extra["review_skip_reason"] == "daily cap 10 reached"
        assert not Task.objects.filter(ticket=waiting).exists()
        assert Session.objects.count() == sessions
        finish(tickets[2])
        tickets[2].merge_extra(set_keys={"reviewed_sha": "new-head"})
        mint(tickets[2])
        assert Task.objects.values("ticket_id").distinct().count() == 10
        assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
        # Every forge and Slack read happens before the write window opens; only the count shares it.
        assert forge.depths
        assert set(forge.depths) == {baseline}
        ConfigSetting.objects.set_value("review_auto_daily_cap", 11)
        mint(waiting)
        assert schedule_external_review(reviewer(12)) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize("failure", ["unreadable", "raises"])
    def test_an_unreadable_assignee_lookup_is_not_an_exemption(self, forge: Forge, failure: str) -> None:
        unknown = reviewer(11)
        if failure == "unreadable":
            forge.logins[unknown.issue_url] = None
        else:
            forge.failures.add(unknown.issue_url)
        assert schedule_external_review(unknown) is ReviewDeclined.PR_STATE_UNKNOWN
        assert not Task.objects.filter(ticket=unknown).exists()
        forge.failures.clear()
        forge.logins[unknown.issue_url] = ("owner",)
        mint(unknown)

    @pytest.mark.parametrize("source", ["reviewer", "assignee", "assignment", "legacy-assignment", "card"])
    def test_requests_that_name_the_owner_are_remembered_and_never_consume_a_slot(
        self, forge: Forge, source: str
    ) -> None:
        fill()
        direct = reviewer(11)
        stale = Ticket.objects.get(pk=direct.pk)
        if source in {"reviewer", "assignee"}:
            forge.logins[direct.issue_url] = ("other-owner",)
        elif source in {"assignment", "legacy-assignment"}:
            ReviewAssignment.objects.create(
                overlay="acme" if source == "assignment" else "", mr_url=direct.issue_url, user_id="U_OWNER"
            )
        else:
            DeferredQuestion.objects.create(
                question="Continue the review?",
                task_session=Session.objects.create(ticket=direct, agent_id="question"),
                answered_at=timezone.now(),
                resolved_via=DeferredQuestion.ResolvedVia.SLACK,
                answer_text="Continue",
            )
        mint(direct)
        direct.refresh_from_db()
        assert direct.extra["review_origin"] == ("direct" if source in {"reviewer", "assignee"} else "manual")
        forge.logins[direct.issue_url] = ()
        ReviewAssignment.objects.all().delete()
        DeferredQuestion.objects.all().delete()
        finish(direct)
        mint(stale)
        assert schedule_external_review(reviewer(12)) is ReviewDeclined.PR_STATE_UNKNOWN
        ConfigSetting.objects.set_value("review_auto_daily_cap", 11)
        mint(reviewer(13))
        assert schedule_external_review(reviewer(14)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_vienna_midnight_reoffers_a_skipped_ticket_before_the_utc_day_changes(self, forge: Forge) -> None:
        with freeze_time("2026-11-07 22:59:59+00:00"):
            fill()
            waiting = reviewer(11)
            assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
        with freeze_time("2026-11-07 23:00:00+00:00"):
            mint(waiting)
            for number in range(12, 21):
                mint(reviewer(number))
            assert schedule_external_review(reviewer(21)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_setting_changes_are_read_for_each_mint_and_zero_keeps_direct_requests(self, forge: Forge) -> None:
        tickets = fill()
        ConfigSetting.objects.set_value("review_auto_daily_cap", 12)
        mint(reviewer(11))
        mint(reviewer(12))
        assert schedule_external_review(reviewer(13)) is ReviewDeclined.PR_STATE_UNKNOWN
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        assert schedule_external_review(reviewer(14)) is ReviewDeclined.PR_STATE_UNKNOWN
        finish(tickets[0])
        assert schedule_external_review(tickets[0]) is ReviewDeclined.PR_STATE_UNKNOWN
        direct = reviewer(15)
        forge.logins[direct.issue_url] = ("owner",)
        mint(direct)

    @pytest.mark.parametrize("value", [-1, "invalid", 1.5, True])
    def test_invalid_setting_falls_back_to_ten_and_logs_one_line(
        self, forge: Forge, caplog: pytest.LogCaptureFixture, value: object
    ) -> None:
        # Persist malformed input as an older/external writer could have done.
        ConfigSetting.objects.create(key="review_auto_daily_cap", value=value)
        review_cap._warn_invalid.cache_clear()
        with caplog.at_level(logging.WARNING):
            assert get_effective_settings().review_auto_daily_cap == 10
            fill()
            waiting = reviewer(11)
            assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
            assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
        lines = [record.getMessage() for record in caplog.records if "review_auto_daily_cap" in record.getMessage()]
        assert len(lines) == 1

    def test_skip_is_logged_once_per_mr_per_vienna_day_without_owner_messages(
        self, forge: Forge, caplog: pytest.LogCaptureFixture
    ) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        waiting = reviewer(1)
        with caplog.at_level(logging.INFO):
            for _ in range(3):
                assert schedule_external_review(Ticket.objects.get(pk=waiting.pk)) is ReviewDeclined.PR_STATE_UNKNOWN
            direct = reviewer(2)
            forge.logins[direct.issue_url] = ("owner",)
            mint(direct)
            with freeze_time("2026-11-07 23:30:00+00:00"):
                assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
        lines = [record.getMessage() for record in caplog.records if "skipped: daily cap" in record.getMessage()]
        assert lines == [
            f"review_admission: {waiting.issue_url} skipped: daily cap 0 reached; 2026-11-07",
            f"review_admission: {waiting.issue_url} skipped: daily cap 0 reached; 2026-11-08",
        ]
        assert not DeferredQuestion.objects.exists()
        assert not TicketDmPost.objects.exists()
        assert not OutboundClaim.objects.exists()
        assert not SendAudit.objects.exists()
        assert not Task.objects.filter(ticket=waiting).exists()

    @pytest.mark.parametrize("resolved_via", ["policy", "agent"])
    def test_automatic_card_answers_do_not_make_a_request_direct(self, forge: Forge, resolved_via: str) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        ticket = reviewer(1)
        DeferredQuestion.objects.create(
            question="Continue the review?",
            task_session=Session.objects.create(ticket=ticket, agent_id="question"),
            answered_at=timezone.now(),
            resolved_via=resolved_via,
            answer_text="Continue",
        )
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize(
        "marker",
        [
            "mr-state:https://gitlab.example/org/app/-/merge_requests/1",
            "mr-state:7f05533fcf443ab400eb30809a3a229a@123456789abc",
        ],
    )
    def test_an_owner_answer_to_an_mr_card_is_direct_across_heads(self, forge: Forge, marker: str) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        ticket = reviewer(1)
        DeferredQuestion.objects.create(
            question="Continue the review?",
            dedupe_marker=marker,
            answered_at=timezone.now(),
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
            answer_text="Continue",
        )
        mint(ticket)

    @pytest.mark.parametrize(
        ("marker", "parked", "about_this_ticket"),
        [
            ("repair-stall:{pk}:reviewing", False, True),
            ("repair-cap:{pk}:reviewing", False, True),
            ("stuck-redispatch-halt:{pk}", False, True),
            ("repair-stall:{other}:reviewing", False, False),
            ("stuck-redispatch-halt:{other}", False, False),
            ("", False, False),
            ("", True, True),
            ("repair-cap:{other}:reviewing", True, False),
        ],
    )
    def test_an_answered_owner_question_counts_when_it_names_this_ticket(
        self, forge: Forge, marker: str, *, parked: bool, about_this_ticket: bool
    ) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        ticket = reviewer(1)
        other = reviewer(2)
        failed = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="reviewing"),
            phase="reviewing",
            status=Task.Status.FAILED,
        )
        DeferredQuestion.objects.create(
            question="Continue the review?",
            dedupe_marker=marker.format(pk=ticket.pk, other=other.pk),
            task_session=Session.objects.create(ticket=other, agent_id="question"),
            parked_task=failed if parked else None,
            answered_at=timezone.now(),
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
            answer_text="Continue",
        )
        result = schedule_external_review(ticket)
        assert isinstance(result, Task) is about_this_ticket

    def test_deciding_whether_the_owner_asked_does_not_query_once_per_answered_question(self, forge: Forge) -> None:
        ticket = reviewer(1)

        def queries_for_one_decision() -> int:
            with CaptureQueriesContext(connection) as queries:
                assert not read_admission_facts(ticket).manual
            return len(queries)

        queries_for_one_decision()
        few = queries_for_one_decision()
        for number in range(2, 40):
            DeferredQuestion.objects.create(
                question="Continue the review?",
                task_session=Session.objects.create(ticket=reviewer(number), agent_id="question"),
                answered_at=timezone.now(),
                resolved_via=DeferredQuestion.ResolvedVia.SLACK,
                answer_text="Continue",
            )
        assert queries_for_one_decision() == few


class TestPristineReviewAdmission:
    @pytest.mark.parametrize("state", ["merged", "closed"])
    @pytest.mark.parametrize("direct", [False, True])
    def test_settled_mrs_are_skipped_even_when_owner_assigned(
        self, forge: Forge, caplog: pytest.LogCaptureFixture, state: str, *, direct: bool
    ) -> None:
        ticket = reviewer(1)
        forge.state = state
        if direct:
            forge.logins[ticket.issue_url] = ("owner",)
        with caplog.at_level(logging.INFO):
            assert schedule_external_review(ticket) is ReviewDeclined.RETIRED
        assert not Task.objects.exists()
        assert not Session.objects.exists()
        assert f"Retired reviewer ticket {ticket.pk}: PR {ticket.issue_url} is {state}" in caplog.messages

    @pytest.mark.parametrize(
        ("notes", "approved_by", "reason"),
        [
            ([{"author": {"username": "colleague"}, "body": "Please fix"}], [], "reviewed by someone else"),
            (
                [{"author": {"username": "Colleague"}, "body": "Thread reply"}, {"system": True}],
                [],
                "reviewed by someone else",
            ),
            ([{"author": {"username": "owner"}, "body": "Looking"}], [], ""),
            ([{"author": {"username": "author"}, "body": "Ready for review"}], [], ""),
            ([{"author": {"username": "AUTHOR"}, "body": "Pushed a fix"}], [], ""),
            ([{"system": True, "author": {"username": "colleague"}, "body": "added 1 commit"}], [], ""),
            ([{"author": {"username": "project_42_bot_9"}, "body": "Status"}], [], ""),
            ([{"user": {"login": "helper", "type": "Bot"}, "body": "Status"}], [], ""),
            ([{"author": {"username": "helper", "bot": True}, "body": "Status"}], [], ""),
            ([], ["colleague"], "approved"),
            ([], ["helper[bot]"], ""),
            ([], ["OWNER"], "approved"),
            ([], ["author"], "approved"),
        ],
    )
    def test_notes_by_others_and_any_approval_touch_the_mr(
        self,
        forge: Forge,
        caplog: pytest.LogCaptureFixture,
        notes: list[RawAPIDict],
        approved_by: list[str],
        reason: str,
    ) -> None:
        skip = bool(reason)
        forge.notes, forge.approved_by = notes, approved_by
        ticket = reviewer(1)
        with caplog.at_level(logging.INFO):
            result = schedule_external_review(ticket)
        if skip:
            assert result is ReviewDeclined.PR_STATE_UNKNOWN
            assert any(f"skipped: {reason}; 2026-11-07" in line for line in caplog.messages)
            ticket.refresh_from_db()
            assert ticket.extra["review_skip_reason"] == reason
        else:
            assert isinstance(result, Task)
        assert Task.objects.count() == (0 if skip else 1)
        forge.notes, forge.approved_by = [], []
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        following = schedule_external_review(reviewer(2))
        assert isinstance(following, Task) if skip else following is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize(
        ("messages", "skip", "unreadable"),
        [
            ([{"ts": "123.456", "reactions": [{"name": "heart", "users": ["U_OTHER"], "count": 1}]}], True, False),
            ([{"ts": "123.456", "reactions": [{"name": "eyes", "users": ["U_OWNER"], "count": 1}]}], False, False),
            ([{"ts": "123.456", "reactions": [{"name": "eyes", "users": ["U_BOT"], "count": 1}]}], False, False),
            ([{"ts": "123.456"}, {"ts": "124.000", "user": "U_OTHER", "text": "I will review"}], True, False),
            ([{"ts": "123.456"}, {"ts": "124.000", "user": "U_OWNER", "text": "Looking"}], False, False),
            ([{"ts": "123.456", "reactions": [{"name": "eyes", "users": ["U_OWNER"], "count": 2}]}], True, True),
        ],
        ids=[
            "messages0-True",
            "messages1-False",
            "messages2-False",
            "messages3-True",
            "messages4-False",
            "messages5-True",
        ],
    )
    def test_slack_reactions_and_replies_by_colleagues_skip_the_mr(
        self,
        forge: Forge,
        caplog: pytest.LogCaptureFixture,
        messages: list[RawAPIDict],
        *,
        skip: bool,
        unreadable: bool,
    ) -> None:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        forge.messages = messages
        with caplog.at_level(logging.INFO):
            for _ in range(3):
                result = schedule_external_review(Ticket.objects.get(pk=ticket.pk))
        if skip:
            assert result is ReviewDeclined.PR_STATE_UNKNOWN
            lines = [line for line in caplog.messages if "skipped:" in line]
            reason = "unreadable merge request" if unreadable else "reacted or replied in the review-request post"
            assert lines == [(f"review_admission: {ticket.issue_url} skipped: {reason}; 2026-11-07")]
        else:
            assert isinstance(result, Task)
        assert Task.objects.count() == (0 if skip else 1)
        assert not DeferredQuestion.objects.exists()
        assert not SendAudit.objects.exists()

    def test_pristine_admission_counts_one_but_skipped_draft_counts_nothing(self, forge: Forge) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        forge.draft = DraftState.DRAFT
        waiting = reviewer(1)
        assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
        assert not Task.objects.exists()
        forge.draft = DraftState.NOT_DRAFT
        mint(reviewer(2))
        assert Task.objects.count() == 1
        assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_owner_assignment_is_exempt_at_cap_even_when_draft_or_touched(self, forge: Forge) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        mint(reviewer(1))
        direct = reviewer(2)
        forge.logins[direct.issue_url] = ("owner",)
        mint(direct)
        finish(direct)
        forge.draft = DraftState.DRAFT
        forge.notes = [{"author": {"username": "colleague"}}]
        mint(direct)
        forge.draft = DraftState.NOT_DRAFT
        forge.notes = []
        ConfigSetting.objects.set_value("review_auto_daily_cap", 2)
        mint(reviewer(3))
        assert schedule_external_review(reviewer(4)) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize(
        "failure",
        [
            "notes",
            "draft",
            "author",
            "head",
            "slack",
            "missing-root",
            "partial-thread",
            "invalid-reactors",
            "invalid-reply-count",
        ],
    )
    def test_unreadable_activity_defers_without_counting_and_logs_once(
        self, forge: Forge, caplog: pytest.LogCaptureFixture, failure: str
    ) -> None:
        ticket = reviewer(1)
        if failure == "notes":
            forge.activity_fails = True
        elif failure == "draft":
            forge.draft = DraftState.UNKNOWN
        elif failure == "author":
            forge.author = ""
        elif failure == "head":
            forge.head = ""
        else:
            ReviewRequestPost.objects.create(
                mr_url=ticket.issue_url, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
            )
            forge.slack_fails = failure == "slack"
            if failure == "missing-root":
                forge.messages = []
            elif failure == "partial-thread":
                forge.messages = [{"ts": "123.456", "reply_count": 4}]
            elif failure == "invalid-reactors":
                forge.messages = [{"ts": "123.456", "reactions": [{"name": "eyes", "users": [""], "count": 1}]}]
            elif failure == "invalid-reply-count":
                forge.messages = [{"ts": "123.456", "reply_count": -1}]
        with caplog.at_level(logging.INFO):
            for _ in range(3):
                assert schedule_external_review(Ticket.objects.get(pk=ticket.pk)) is ReviewDeclined.PR_STATE_UNKNOWN
        assert len([line for line in caplog.messages if "skipped:" in line]) == 1
        assert not Task.objects.exists()
        assert not Session.objects.exists()
        forge.activity_fails = forge.slack_fails = False
        forge.draft = DraftState.NOT_DRAFT
        forge.author, forge.head = "author", "a" * 40
        forge.messages = [{"ts": "123.456"}]
        mint(ticket)

    def test_a_legacy_broadcast_is_read_live_and_root_is_reused(self, forge: Forge) -> None:
        ticket = reviewer(1)
        ScannedBroadcast.objects.create(
            channel="C_REVIEW", slack_ts="123.456", mr_urls=[ticket.issue_url], classification="pending"
        )
        mint(ticket)
        assert forge.thread_reads == 1
        finish(ticket)
        forge.messages = [{"ts": "123.456"}, {"ts": "124.000", "user": "U_OTHER"}]
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        assert Task.objects.count() == 1

    def test_activity_is_read_again_after_an_automatic_review_finishes(self, forge: Forge) -> None:
        ticket = reviewer(1)
        mint(ticket)
        finish(ticket)
        forge.notes = [{"author": {"username": "colleague"}, "body": "Please fix this line"}]
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        assert Task.objects.count() == 1

    def test_a_stored_verdict_for_the_current_head_skips_and_a_new_head_does_not(
        self, forge: Forge, caplog: pytest.LogCaptureFixture
    ) -> None:
        ticket = reviewer(1)
        store_verdict(ticket, head="a" * 40)
        with caplog.at_level(logging.INFO):
            assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        assert any("skipped: already reviewed at this head; 2026-11-07" in line for line in caplog.messages)
        assert not Task.objects.exists()
        forge.head = "b" * 40
        mint(ticket)

    def test_a_failed_attempt_that_stored_no_verdict_is_retried_at_the_same_head(self, forge: Forge) -> None:
        ticket = reviewer(1)
        mint(ticket)
        Task.objects.filter(ticket=ticket).update(status=Task.Status.FAILED)
        mint(ticket)
        assert Task.objects.filter(ticket=ticket).count() == 2

    def test_requests_to_the_owner_are_reviewed_although_the_head_has_a_verdict_or_is_a_draft(
        self, forge: Forge
    ) -> None:
        ticket = reviewer(1)
        store_verdict(ticket, head="a" * 40)
        forge.draft = DraftState.DRAFT
        forge.logins[ticket.issue_url] = ("owner",)
        mint(ticket)

    @pytest.mark.parametrize(
        "taken",
        [
            {"notes": [{"author": {"username": "colleague"}, "body": "Looking"}]},
            {"approved_by": ["colleague"]},
            {"messages": [{"ts": "123.456", "reactions": [{"name": "eyes", "users": ["U_COLLEAGUE"], "count": 1}]}]},
        ],
        ids=["a colleague's note", "a colleague's approval", "a colleague's reaction on the post"],
    )
    def test_a_review_admitted_at_the_head_whose_run_failed_runs_again_whoever_took_it_since(
        self, forge: Forge, taken: dict[str, object]
    ) -> None:
        ticket = self._admitted_and_failed(forge)
        for name, value in taken.items():
            setattr(forge, name, value)

        mint(ticket)

        assert Task.objects.filter(ticket=ticket).count() == 2

    def test_a_later_head_after_a_failed_run_is_reviewed_again_whoever_has_it_in_hand(self, forge: Forge) -> None:
        ticket = self._admitted_and_failed(forge)
        forge.head = "b" * 40
        forge.notes = [{"author": {"username": "colleague"}, "body": "Looking"}]

        assert isinstance(schedule_external_review(ticket), Task)

    @pytest.mark.parametrize("looked", [False, True], ids=["untouched", "a colleague's note"])
    @pytest.mark.parametrize("ran", [False, True], ids=["stopped before it ran", "its run ended after the stop"])
    def test_a_run_the_owner_stopped_stays_stopped_at_a_later_head(
        self, forge: Forge, *, looked: bool, ran: bool
    ) -> None:
        ticket = self._admitted_and_stopped_by_the_owner(forge)
        if ran:
            TaskAttempt.objects.create(
                task=ticket.tasks.get(),
                ended_at=timezone.now(),
                exit_code=1,
                error="cancelled: the owner said stop (run interrupted: lease lost)",
            )
        forge.head = "b" * 40
        if looked:
            forge.notes = [{"author": {"username": "colleague"}, "body": "Looking"}]

        assert schedule_external_review(ticket, head_sha=forge.head) is ReviewDeclined.PR_STATE_UNKNOWN

        assert ticket.tasks.count() == 1
        assert Ticket.objects.get(pk=ticket.pk).extra[SKIP_HEAD_KEY] == forge.head

    @pytest.mark.parametrize(
        ("first_ask", "asked_again"),
        [
            (ReviewAssignment.Trigger.MENTION, "an answered card"),
            (ReviewAssignment.Trigger.ASSIGNED, ReviewAssignment.Trigger.MENTION),
            (ReviewAssignment.Trigger.MENTION, ReviewAssignment.Trigger.MENTION),
            (ReviewAssignment.Trigger.ASSIGNED, ReviewAssignment.Trigger.REACTION),
            (ReviewAssignment.Trigger.REACTION, ReviewAssignment.Trigger.REACTION),
        ],
        ids=[
            "an answered card",
            "their mention over a hand-over",
            "their mention again",
            "their reaction",
            "their reaction again",
        ],
    )
    def test_a_stopped_review_goes_on_at_a_later_head_once_he_asks_for_it_after_the_stop(
        self, forge: Forge, first_ask: str, asked_again: str
    ) -> None:
        ticket = self._asked_and_stopped_by_the_owner(forge, first_ask)

        with freeze_time("2026-11-07 12:30:00+00:00"):
            if asked_again == "an answered card":
                card = DeferredQuestion.objects.create(
                    question="Review it again?",
                    task_session=Session.objects.create(ticket=ticket, agent_id="question"),
                    answered_at=timezone.now(),
                    resolved_via=DeferredQuestion.ResolvedVia.SLACK,
                    answer_text="Yes",
                )
                card.audits.create(action="answered", resolver_id="slack:U_OWNER")
            else:
                ReviewAssignment.record(self._ask(ticket, asked_again, message=_AFTER_THE_STOP))

            assert isinstance(schedule_external_review(Ticket.objects.get(pk=ticket.pk)), Task)

    @pytest.mark.parametrize(
        ("first_ask", "ask", "message"),
        [
            (ReviewAssignment.Trigger.MENTION, ReviewAssignment.Trigger.MENTION, _FIRST_ASK),
            (ReviewAssignment.Trigger.MENTION, ReviewAssignment.Trigger.MENTION, _BEFORE_THE_STOP),
            (ReviewAssignment.Trigger.ASSIGNED, ReviewAssignment.Trigger.MENTION, _BEFORE_THE_STOP),
            (ReviewAssignment.Trigger.MENTION, ReviewAssignment.Trigger.ASSIGNED, _AFTER_THE_STOP),
            (ReviewAssignment.Trigger.ASSIGNED, ReviewAssignment.Trigger.ASSIGNED, _AFTER_THE_STOP),
        ],
        ids=[
            "the same message",
            "their message from before the stop, read after it",
            "their message from before the stop, over a hand-over",
            "a later hand-over",
            "a hand-over repeated later",
        ],
    )
    def test_no_ask_of_his_made_after_the_stop_keeps_it_stopped(
        self, forge: Forge, first_ask: str, ask: str, message: str
    ) -> None:
        ticket = self._asked_and_stopped_by_the_owner(forge, first_ask)

        with freeze_time("2026-11-07 12:30:00+00:00"):
            ReviewAssignment.record(self._ask(ticket, ask, message=message))

            assert schedule_external_review(Ticket.objects.get(pk=ticket.pk)) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize(("sender", "overlay"), [("U_ADMIN", "t3-teatree"), ("U_OWNER", "sibling")])
    def test_another_person_or_overlays_ask_leaves_the_stop_in_place(
        self, forge: Forge, sender: str, overlay: str
    ) -> None:
        ticket = self._asked_and_stopped_by_the_owner(forge, ReviewAssignment.Trigger.MENTION)
        ask = self._ask(ticket, ReviewAssignment.Trigger.MENTION, message=_AFTER_THE_STOP)
        ReviewAssignment.record(replace(ask, user_id=sender, overlay=overlay))
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize("resolver", ["slack:U_ADMIN", ""])
    def test_only_the_audited_owner_can_resume_a_stopped_review(self, forge: Forge, resolver: str) -> None:
        ticket = self._asked_and_stopped_by_the_owner(forge, ReviewAssignment.Trigger.MENTION)
        card = DeferredQuestion.objects.create(
            question="Review it again?",
            task_session=Session.objects.create(ticket=ticket, agent_id="question"),
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
            answered_at=datetime.fromisoformat(_AFTER_THE_STOP),
            answer_text="Yes",
        )
        if resolver:
            card.audits.create(action="answered", resolver_id=resolver)
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_an_owner_answer_in_another_overlay_leaves_the_stop_in_place(self, forge: Forge) -> None:
        ticket = self._asked_and_stopped_by_the_owner(forge, ReviewAssignment.Trigger.MENTION)
        card = DeferredQuestion.objects.create(
            question="Review it again?",
            dedupe_marker=f"mr-state:{ticket.issue_url}",
            evidence={"private_context": {"overlay": "sibling"}},
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
            answered_at=datetime.fromisoformat(_AFTER_THE_STOP),
            answer_text="Yes",
        )
        card.audits.create(action="answered", resolver_id="slack:U_OWNER")
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize("invalid", ["inf", "-inf", "NaN", "broken"])
    def test_a_malformed_message_time_holds_until_a_dated_ask(self, forge: Forge, invalid: str) -> None:
        ticket = self._asked_and_stopped_by_the_owner(forge, ReviewAssignment.Trigger.MENTION)
        ReviewAssignment.objects.filter(mr_url=ticket.issue_url).update(slack_ts=invalid)
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        assert ReviewAssignment.record(self._ask(ticket, ReviewAssignment.Trigger.MENTION, message=_AFTER_THE_STOP))
        mint(ticket)

    def test_a_message_from_a_year_before_keeps_it_stopped(self, forge: Forge) -> None:
        ticket = self._asked_and_stopped_by_the_owner(
            forge, ReviewAssignment.Trigger.MENTION, at="2025-11-06 12:00:00+00:00"
        )

        with freeze_time("2026-11-07 12:30:00+00:00"):
            ReviewAssignment.record(self._ask(ticket, ReviewAssignment.Trigger.MENTION, message=_A_YEAR_BEFORE))

            assert schedule_external_review(Ticket.objects.get(pk=ticket.pk)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_the_stop_word_that_halts_a_coordinator_ends_its_review_run_but_not_later_heads(self, forge: Forge) -> None:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        run = schedule_external_review(ticket, head_sha=forge.head)
        assert isinstance(run, Task)
        coordinator = self._coordinator_in("C1")
        Task.objects.filter(pk=run.pk).update(execution_reason=f"{dispatch_origin_tag(coordinator.pk)}Review it.")

        halt_coordinators(ticket.overlay, "C1")
        forge.head = "b" * 40

        assert Task.objects.get(pk=run.pk).status == Task.Status.FAILED
        assert isinstance(schedule_external_review(Ticket.objects.get(pk=ticket.pk), head_sha=forge.head), Task)

    def test_a_push_after_a_stored_coordinator_cancel_starts_a_review(self, forge: Forge) -> None:
        ticket = reviewer(1)
        run = mint(ticket)
        record_cancel(run, "the owner said stop (dispatched by coordinator task 42)", source="owner")
        forge.head = "b" * 40
        assert isinstance(schedule_external_review(ticket, head_sha=forge.head), Task)

    def test_a_manual_review_waits_when_the_owners_identity_cannot_be_read(self, forge: Forge) -> None:
        ticket = self._asked_and_stopped_by_the_owner(forge, ReviewAssignment.Trigger.MENTION)
        with patch.object(forge, "get_messaging", side_effect=RuntimeError("Slack identity unavailable")):
            assert schedule_external_review(ticket, head_sha=forge.head) is ReviewDeclined.PR_STATE_UNKNOWN
        assert ticket.tasks.count() == 1

    @staticmethod
    def _coordinator_in(channel: str) -> Task:
        holder = Ticket.objects.create(overlay="t3-teatree")
        ThreadBinding.bind(ticket=holder, channel=channel, thread_ts=f"{holder.pk}.0")
        session = Session.objects.create(ticket=holder, overlay="t3-teatree")
        return Task.objects.create(ticket=holder, session=session, phase="coordinating", status=Task.Status.CLAIMED)

    def _asked_and_stopped_by_the_owner(self, forge: Forge, trigger: str, *, at: str = _FIRST_ASK) -> Ticket:
        ticket = reviewer(1)
        ReviewAssignment.objects.create(
            overlay=ticket.overlay,
            mr_url=ticket.issue_url,
            user_id="U_OWNER",
            channel="C_REVIEW",
            slack_ts=_slack_ts(at),
            trigger=trigger,
            mention_dispatch=ReviewAssignment.MentionDispatch.COVERED
            if trigger == ReviewAssignment.Trigger.MENTION
            else "",
            observed_at=datetime.fromisoformat(at),
        )
        mint(ticket)
        record_cancel(ticket.tasks.get(), "the owner said stop", source="owner")
        forge.head = "b" * 40
        assert schedule_external_review(Ticket.objects.get(pk=ticket.pk)) is ReviewDeclined.PR_STATE_UNKNOWN
        return ticket

    @staticmethod
    def _ask(ticket: Ticket, trigger: str, *, message: str) -> ReviewIntent:
        return ReviewIntent(
            ticket.issue_url,
            "U_OWNER",
            "C_REVIEW",
            _slack_ts(message),
            trigger,
            overlay=ticket.overlay,
            verified_mention=trigger == ReviewAssignment.Trigger.MENTION,
        )

    def test_a_run_dropped_by_hand_is_decided_again_on_who_has_it_in_hand(self, forge: Forge) -> None:
        ticket = self._admitted_and_failed(forge)
        TaskAttempt.objects.create(task=ticket.tasks.get(), ended_at=timezone.now(), error=f"{CANCELLED_PREFIX}by hand")
        forge.notes = [{"author": {"username": "colleague"}, "body": "Looking"}]

        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_a_review_admitted_at_the_head_still_waits_while_its_merge_request_is_a_draft(self, forge: Forge) -> None:
        ticket = self._admitted_and_failed(forge)
        forge.draft = DraftState.DRAFT

        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_a_review_admitted_on_an_earlier_day_whose_run_died_runs_again_with_todays_cap_full(
        self, forge: Forge
    ) -> None:
        ticket = self._admitted_and_failed(forge)
        ticket.merge_extra(set_keys={SLOT_DAY_KEY: "2026-01-05"})
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        mint(reviewer(2))

        mint(ticket)

        assert Task.objects.filter(ticket=ticket).count() == 2
        assert Ticket.objects.get(pk=ticket.pk).extra[SLOT_DAY_KEY] == "2026-01-05"

    @staticmethod
    def _admitted_and_stopped_by_the_owner(forge: Forge) -> Ticket:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        assert isinstance(schedule_external_review(ticket, head_sha=forge.head), Task)
        record_cancel(ticket.tasks.get(), "the owner said stop", source="owner")
        return Ticket.objects.get(pk=ticket.pk)

    @staticmethod
    def _admitted_and_failed(forge: Forge) -> Ticket:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        assert isinstance(schedule_external_review(ticket, head_sha=forge.head), Task)
        Task.objects.filter(ticket=ticket).update(status=Task.Status.FAILED)
        return Ticket.objects.get(pk=ticket.pk)

    def test_every_slack_read_of_the_post_happens_before_the_write_window(self, forge: Forge) -> None:
        baseline = len(connection.atomic_blocks)
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        mint(ticket)
        assert forge.thread_reads == 1
        assert set(forge.depths) == {baseline}


class TestFullDayReads:
    def test_a_merge_request_over_the_cap_costs_no_pristine_read(self, forge: Forge) -> None:
        fill()
        forge.depths.clear()
        forge.activity_reads = forge.thread_reads = 0
        waiting = reviewer(11)
        ReviewRequestPost.objects.create(
            mr_url=waiting.issue_url, overlay=waiting.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
        assert forge.activity_reads == 0
        assert forge.thread_reads == 0
        # Only the author and assignee lookups are made: an own or assigned request is exempt from the cap.
        assert len(forge.depths) == 2


class TestPresentHours:
    def test_an_automatic_review_waits_for_present_hours_without_the_pristine_reads(self, forge: Forge) -> None:
        ticket = reviewer(1)
        with away_hours():
            assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        assert not Task.objects.exists()
        assert forge.activity_reads == forge.thread_reads == 0
        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"] == "away hours: colleague reviews run in present hours"
        mint(ticket)
        ticket.refresh_from_db()
        assert "review_skip_reason" not in ticket.extra
        assert ticket.extra["review_skip_day"] == "2026-11-07"

    def test_a_request_naming_the_owner_on_the_forge_waits_for_present_hours_and_is_not_counted(
        self, forge: Forge
    ) -> None:
        fill()
        assigned = reviewer(11)
        forge.logins[assigned.issue_url] = ("owner",)
        with away_hours():
            assert schedule_external_review(assigned) is ReviewDeclined.PR_STATE_UNKNOWN
        assert not Task.objects.filter(ticket=assigned).exists()
        mint(assigned)
        finish(assigned)
        forge.logins[assigned.issue_url] = ()
        # The assignment is remembered, so a later head is held in away hours too, and exempt after.
        with away_hours():
            assert schedule_external_review(assigned) is ReviewDeclined.PR_STATE_UNKNOWN
        mint(assigned)
        assert schedule_external_review(reviewer(12)) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize("source", ["assignment", "card"])
    def test_a_request_made_by_hand_is_reviewed_in_away_hours_and_is_not_counted(
        self, forge: Forge, source: str
    ) -> None:
        fill()
        asked = reviewer(11)
        if source == "assignment":
            ReviewAssignment.objects.create(overlay="acme", mr_url=asked.issue_url, user_id="U_OWNER")
        else:
            DeferredQuestion.objects.create(
                question="Continue the review?",
                task_session=Session.objects.create(ticket=asked, agent_id="question"),
                answered_at=timezone.now(),
                resolved_via=DeferredQuestion.ResolvedVia.SLACK,
                answer_text="Continue",
            )
        with away_hours():
            mint(asked)
        asked.refresh_from_db()
        assert asked.extra["review_origin"] == "manual"
        assert schedule_external_review(reviewer(12)) is ReviewDeclined.PR_STATE_UNKNOWN


class TestSlotAccounting:
    def test_summer_time_moves_the_owners_midnight_to_2200_utc(self, forge: Forge) -> None:
        with freeze_time("2027-03-28 21:59:59+00:00"):
            fill()
            waiting = reviewer(11)
            assert schedule_external_review(waiting) is ReviewDeclined.PR_STATE_UNKNOWN
        with freeze_time("2027-03-28 22:00:00+00:00"):
            mint(waiting)

    @pytest.mark.parametrize(
        "prefix", [CANCELLED_PREFIX, SUPERSEDED_PREFIX, HEAD_SUPERSEDED_PREFIX, f"{FailureKind.ISSUE_CLOSED}: "]
    )
    def test_a_review_that_never_ran_frees_its_slot_and_a_failed_run_keeps_it(self, forge: Forge, prefix: str) -> None:
        tickets = fill()
        for ticket, error in ((tickets[0], f"{prefix}review no longer needed"), (tickets[1], "outage_death: refused")):
            task = Task.objects.get(ticket=ticket)
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=error)
            Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
        mint(reviewer(11))
        assert schedule_external_review(reviewer(12)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_a_review_retired_because_the_merge_request_ended_frees_its_slot(self, forge: Forge) -> None:
        tickets = fill()
        payload = cast("ActionPayload", {"ticket_id": tickets[0].pk, "reason": "PR merged"})

        reviewer_task_orphaned(payload)

        assert Task.objects.get(ticket=tickets[0]).status == Task.Status.COMPLETED
        mint(reviewer(11))
        assert schedule_external_review(reviewer(12)) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize("prefix", [CANCELLED_PREFIX, HEAD_SUPERSEDED_PREFIX])
    @pytest.mark.parametrize(
        "spend",
        [
            {"output_tokens": 120},
            {"input_tokens": 900},
            {"cost_usd": 0.12},
            {"usage_unknown": True},
            {"lane": TaskAttempt.Lane.SUBSCRIPTION},
        ],
    )
    def test_a_run_that_ran_turns_keeps_its_slot_when_it_ends_cancelled_or_refused_for_a_moved_head(
        self, forge: Forge, prefix: str, spend: dict[str, object]
    ) -> None:
        tickets = fill()
        task = Task.objects.get(ticket=tickets[0])
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=1, error=f"{prefix}it ended mid-way", **spend
        )
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)

        assert schedule_external_review(reviewer(11)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_a_park_before_a_turn_keeps_a_pending_reservation_and_does_not_stop_a_later_retirement(
        self, forge: Forge
    ) -> None:
        tickets = fill()
        for ticket in tickets[:2]:
            task = Task.objects.get(ticket=ticket)
            TaskAttempt.objects.create(
                task=task, ended_at=timezone.now(), exit_code=1, error=f"{LIMIT_PARKED_PREFIX}admission: window active"
            )
        eleventh = reviewer(11)
        assert schedule_external_review(eleventh) is ReviewDeclined.PR_STATE_UNKNOWN

        reviewer_task_orphaned(cast("ActionPayload", {"ticket_id": tickets[0].pk, "reason": "PR merged"}))

        mint(eleventh)
        assert schedule_external_review(reviewer(12)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_a_park_after_turns_with_unreadable_spend_keeps_the_slot_through_a_retirement(self, forge: Forge) -> None:
        tickets = fill()
        task = Task.objects.get(ticket=tickets[0])
        reason = f"{LIMIT_PARKED_PREFIX}all accounts exhausted"
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=reason)
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=reason, usage_unknown=True)

        reviewer_task_orphaned(cast("ActionPayload", {"ticket_id": tickets[0].pk, "reason": "PR merged"}))

        assert schedule_external_review(reviewer(11)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_one_line_per_day_while_the_stored_reason_follows_the_current_skip(
        self, forge: Forge, caplog: pytest.LogCaptureFixture
    ) -> None:
        ticket = reviewer(1)
        with caplog.at_level(logging.INFO):
            with away_hours():
                assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
            ticket.refresh_from_db()
            assert ticket.extra["review_skip_reason"] == "away hours: colleague reviews run in present hours"
            ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
            for _ in range(2):
                assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"] == "daily cap 0 reached"
        lines = [line for line in caplog.messages if "review_admission:" in line]
        assert [line.split(" skipped: ")[1] for line in lines] == [
            "away hours: colleague reviews run in present hours; 2026-11-07",
        ]


def failed_review(ticket: Ticket, phase: str) -> None:
    ticket.merge_extra(set_keys={"reviewed_sha": "a" * 40})
    with freeze_time("2026-11-06 12:00:00+00:00"):
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id=phase),
            phase=phase,
            status=Task.Status.FAILED,
        )
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="outage_death: refused")


class TestReviewFindings:
    def test_a_draft_is_skipped_with_its_own_reason(self, forge: Forge) -> None:
        ticket = reviewer(1)
        forge.draft = DraftState.DRAFT
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"] == "draft"

    @pytest.mark.parametrize("forbids", [True, False])
    def test_the_posture_decides_through_the_registered_resolver(self, forge: Forge, *, forbids: bool) -> None:
        resolved = SimpleNamespace(
            mode=SimpleNamespace(allows=lambda action: action != "colleague_pr_review" or not forbids), fail_open=False
        )
        with patch("teatree.core.mode_resolution.resolve_active_mode", return_value=resolved):
            result = schedule_external_review(reviewer(1))
        assert isinstance(result, Task) is (not forbids)

    @pytest.mark.parametrize(
        "reply",
        [
            {"ts": "124.000", "bot_id": "B_PIPELINE", "subtype": "bot_message", "text": "pipeline passed"},
            {"ts": "124.000", "user": "U_APP", "bot_id": "B_APP", "text": "deploy started"},
        ],
    )
    def test_a_reply_by_another_integration_leaves_the_post_untouched(self, forge: Forge, reply: RawAPIDict) -> None:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        forge.messages = [{"ts": "123.456", "reply_count": 1}, reply]
        mint(ticket)

    @pytest.mark.parametrize(
        "root",
        [
            {"ts": "123.456", "reactions": [{"name": "heart", "users": ["U_OTHER"], "count": "garbage"}]},
            {"ts": "123.456", "reply_count": "x", "reactions": [{"name": "heart", "users": ["U_OTHER"], "count": 1}]},
            {"ts": "123.456", "reply_count": -2, "reactions": [{"name": "heart", "users": ["U_OTHER"], "count": 1}]},
        ],
    )
    def test_a_malformed_count_is_unreadable_even_when_someone_else_reacted(
        self, forge: Forge, root: RawAPIDict
    ) -> None:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        forge.messages = [root]
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"] == "unreadable merge request"

    def test_a_refused_review_mint_records_its_reason_as_the_skip(self, forge: Forge) -> None:
        ticket = reviewer(1)

        with patch("teatree.core.factory.phase_task_mint.wanted_refusal", return_value="the ticket is not wanted"):
            assert schedule_external_review(ticket) is ReviewDeclined.NOTHING_OWED

        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"] == "the ticket is not wanted"
        assert not Task.objects.exists()

    def test_a_slot_that_opens_after_the_facts_were_read_admits_nothing_unchecked(self, forge: Forge) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        ticket = reviewer(1)
        forge.draft = DraftState.DRAFT
        facts = read_admission_facts(ticket)
        assert not facts.checked
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        with transaction.atomic():
            assert review_admission_declined(ticket, facts) is True
        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"].startswith("not checked")
        assert not Task.objects.exists()
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"] == "draft"

    def test_a_read_inside_the_preread_scope_returns_the_facts_read_before_the_window(self, forge: Forge) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        ticket = reviewer(1)
        forge.draft = DraftState.DRAFT

        with preread_admission_facts([ticket]):
            ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
            inside = read_admission_facts(ticket)

        assert not inside.checked
        assert read_admission_facts(ticket).checked

    def test_a_manual_request_stays_manual_in_away_hours_after_its_source_is_gone(self, forge: Forge) -> None:
        ticket = reviewer(1)
        ReviewAssignment.objects.create(overlay="acme", mr_url=ticket.issue_url, user_id="U_OWNER")
        with away_hours():
            mint(ticket)
        finish(ticket)
        ReviewAssignment.objects.filter(mr_url=ticket.issue_url).delete()
        with away_hours():
            mint(ticket)
        assert Task.objects.filter(ticket=ticket).count() == 2

    @pytest.mark.parametrize("prefix", [CANCELLED_PREFIX, SUPERSEDED_PREFIX])
    def test_a_cancellation_or_supersession_after_a_run_keeps_the_slot_it_consumed(
        self, forge: Forge, prefix: str
    ) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        ran = reviewer(1)
        task = mint(ran)
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, error="")
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=1, error=f"{prefix}review no longer needed"
        )
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
        assert schedule_external_review(reviewer(2)) is ReviewDeclined.PR_STATE_UNKNOWN

    @pytest.mark.parametrize(("state", "reason"), [("unknown", "unreadable merge request"), ("merged", "merged")])
    def test_an_unreadable_or_settled_merge_request_leaves_its_reason(
        self, forge: Forge, caplog: pytest.LogCaptureFixture, state: str, reason: str
    ) -> None:
        ticket = reviewer(1)
        forge.state = state
        with caplog.at_level(logging.INFO):
            for _ in range(2):
                assert schedule_external_review(Ticket.objects.get(pk=ticket.pk)) is not None
        stored = Ticket.objects.get(pk=ticket.pk).extra
        assert stored["review_skip_reason"] == reason
        assert [line for line in caplog.messages if f"skipped: {reason}; 2026-11-07" in line] == [
            f"review_admission: {ticket.issue_url} skipped: {reason}; 2026-11-07"
        ]

    def test_an_own_merge_request_is_left_alone_counted_nowhere_and_never_held(self, forge: Forge) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        own = reviewer(1)
        forge.author = "OWNER"
        with away_hours():
            mint(own)
        own.refresh_from_db()
        assert own.extra["review_origin"] == "own"
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        forge.author = "author"
        mint(reviewer(2))

    def test_an_own_merge_request_is_known_by_the_handles_its_tickets_overlay_derives(self, forge: Forge) -> None:
        def per_overlay(overlay_name: str | None = None, **kwargs: bool) -> UserSettings:
            settings = get_effective_settings(overlay_name, **kwargs)
            return replace(settings, user_identity_aliases=["acme-owner"]) if overlay_name == "acme" else settings

        forge.author = "acme-owner"
        ticket = Ticket.objects.create(overlay="acme", issue_url=f"{_URL}1", role=Ticket.Role.REVIEWER)

        with patch("teatree.config.get_effective_settings", side_effect=per_overlay):
            assert read_admission_facts(ticket).own

    def test_only_a_ticket_admitted_as_automatic_takes_a_slot(self, forge: Forge) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        for number in (1, 2):
            enqueued = reviewer(number)
            Task.objects.create(
                ticket=enqueued,
                session=Session.objects.create(ticket=enqueued, agent_id="reviewing"),
                phase="reviewing",
            )
        mint(reviewer(3))
        assert schedule_external_review(reviewer(4)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_a_task_enqueued_by_hand_on_a_ticket_admitted_earlier_takes_no_slot_today(self, forge: Forge) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        with freeze_time("2026-11-06 12:00:00+00:00"):
            admitted = reviewer(1)
            mint(admitted)
            finish(admitted)
        enqueued = Task.objects.create(
            ticket=admitted, session=Session.objects.create(ticket=admitted, agent_id="dashboard"), phase="reviewing"
        )
        assert enqueued.status == Task.Status.PENDING
        mint(reviewer(2))
        assert schedule_external_review(reviewer(3)) is ReviewDeclined.PR_STATE_UNKNOWN

    def test_an_assignment_met_in_away_hours_is_remembered_although_it_waits(self, forge: Forge) -> None:
        ticket = reviewer(1)
        forge.logins[ticket.issue_url] = ("owner",)
        with away_hours():
            assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        ticket.refresh_from_db()
        assert ticket.extra["review_origin"] == "direct"
        forge.logins[ticket.issue_url] = ()
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        mint(ticket)

    @pytest.mark.parametrize("head", [HEAD_SHA_UNREADABLE, "   "])
    def test_a_head_the_forge_did_not_name_is_never_pristine(self, forge: Forge, head: str) -> None:
        ticket = reviewer(1)
        forge.head = head
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"] == "unreadable merge request"
        assert not Task.objects.exists()

    def test_a_note_without_a_readable_author_is_unreadable(self, forge: Forge) -> None:
        ticket = reviewer(1)
        forge.notes = [{"author": {"username": "   "}, "body": "Please fix"}]
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        ticket.refresh_from_db()
        assert ticket.extra["review_skip_reason"] == "unreadable merge request"

    @pytest.mark.parametrize(
        "logins",
        [("colleague",), ("colleague", "project_9_bot"), ("colleague", "factory-bot"), ("project_9_bot",)],
    )
    def test_a_merge_request_of_a_repository_reviewed_unasked_is_reviewed_whoever_it_names(
        self, forge: Forge, logins: tuple[str, ...] | None
    ) -> None:
        ticket = reviewer(1)
        forge.logins[ticket.issue_url] = logins
        with declaring([entry("app", "org/app", actions=["read", "review", "review_unasked"])]):
            result = schedule_external_review(ticket)
        ticket.refresh_from_db()
        assert ticket.extra.get("review_skip_reason", "") == ""
        assert isinstance(result, Task)

    def test_a_repair_sweep_reads_the_admission_before_its_write_window(self, forge: Forge) -> None:
        baseline = len(connection.atomic_blocks)
        ticket = reviewer(1)
        failed_review(ticket, "reviewing")
        assert redispatch_stuck_tickets() == 1
        assert forge.depths
        assert set(forge.depths) == {baseline}
        assert Task.objects.filter(ticket=ticket, status=Task.Status.PENDING).count() == 1


class TestTheSlotCountReadsOneLocalDay(TestCase):
    def test_a_count_read_across_midnight_counts_the_day_it_began_in(self) -> None:
        before = datetime(2026, 11, 7, 22, 59, 59, 999000, tzinfo=UTC)
        held = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url=f"{_URL}1",
            role=Ticket.Role.REVIEWER,
            extra={ORIGIN_KEY: AUTOMATIC, SLOT_DAY_KEY: "2026-11-07"},
        )
        task = Task.objects.create(ticket=held, session=Session.objects.create(ticket=held), phase="reviewing")
        Task.objects.filter(pk=task.pk).update(created_at=before - timedelta(hours=1))

        clock = chain([before], repeat(before + timedelta(milliseconds=2)))
        with patch("teatree.core.models.ticket_review_admission.timezone.now", side_effect=clock):
            assert list(_automatic_tickets_today(_owner_today())) == [held]

    def test_an_admission_across_midnight_stamps_the_day_its_cap_was_checked_on(self) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        automatic_slot(1, slot_day="2026-11-08", task_created=datetime(2026, 11, 7, 23, 0, 0, 500000, tzinfo=UTC))
        fresh = Ticket.objects.create(overlay="t3-teatree", issue_url=f"{_URL}2", role=Ticket.Role.REVIEWER)
        before = datetime(2026, 11, 7, 22, 59, 59, 999000, tzinfo=UTC)

        clock = chain([before], repeat(before + timedelta(milliseconds=2)))
        with patch("teatree.core.models.ticket_review_admission.timezone.now", side_effect=clock):
            assert review_admission_declined(fresh, AdmissionFacts()) is False
        assert Ticket.objects.get(pk=fresh.pk).extra[SLOT_DAY_KEY] == "2026-11-07"

    def test_a_slot_stamped_before_midnight_counts_for_that_day_when_its_task_lands_after_it(self) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        automatic_slot(1, slot_day="2026-11-07", task_created=datetime(2026, 11, 7, 23, 0, 0, 1000, tzinfo=UTC))
        other = Ticket.objects.create(overlay="t3-teatree", issue_url=f"{_URL}2", role=Ticket.Role.REVIEWER)
        with freeze_time("2026-11-07 22:59:59.999+00:00"):
            assert daily_slot_open(other) is False

    def test_that_slot_does_not_count_on_the_next_day(self) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        automatic_slot(1, slot_day="2026-11-07", task_created=datetime(2026, 11, 7, 23, 0, 0, 1000, tzinfo=UTC))
        other = Ticket.objects.create(overlay="t3-teatree", issue_url=f"{_URL}2", role=Ticket.Role.REVIEWER)
        with freeze_time("2026-11-08 00:00:01+00:00"):
            assert daily_slot_open(other) is True

    def test_the_last_hour_of_the_25_hour_autumn_day_counts_for_that_day(self) -> None:
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        automatic_slot(1, slot_day="2026-10-25", task_created=datetime(2026, 10, 25, 22, 30, tzinfo=UTC))
        other = Ticket.objects.create(overlay="t3-teatree", issue_url=f"{_URL}2", role=Ticket.Role.REVIEWER)
        with freeze_time("2026-10-25 22:45:00+00:00"):
            assert daily_slot_open(other) is False


def automatic_slot(number: int, *, slot_day: str, task_created: datetime) -> Ticket:
    held = Ticket.objects.create(
        overlay="t3-teatree",
        issue_url=f"{_URL}{number}",
        role=Ticket.Role.REVIEWER,
        extra={ORIGIN_KEY: AUTOMATIC, SLOT_DAY_KEY: slot_day},
    )
    task = Task.objects.create(ticket=held, session=Session.objects.create(ticket=held), phase="reviewing")
    Task.objects.filter(pk=task.pk).update(created_at=task_created)
    return held


class TestThePostAuthorDoesNotTakeTheirOwnRequest:
    @pytest.mark.parametrize("reaction", [True, False])
    def test_the_author_s_own_reaction_or_reply_keeps_automatic_review_available(
        self, forge: Forge, *, reaction: bool
    ) -> None:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        root: RawAPIDict = {"ts": "123.456", "user": "U_AUTHOR"}
        forge.messages = [root]
        if reaction:
            root["reactions"] = [{"name": "fire", "users": ["U_AUTHOR"], "count": 1}]
        else:
            root["reply_count"] = 1
            forge.messages.append({"ts": "124.000", "user": "U_AUTHOR", "text": "any taker?"})
        assert isinstance(schedule_external_review(ticket), Task)

    def test_a_colleague_reacting_beside_the_author_still_takes_the_review(self, forge: Forge) -> None:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        forge.messages = [
            {
                "ts": "123.456",
                "user": "U_AUTHOR",
                "reactions": [{"name": "eyes", "users": ["U_AUTHOR", "U_OTHER"], "count": 2}],
            }
        ]
        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == "reacted or replied in the review-request post"


class TestIntegrationDoesNotBlockPristineReview:
    @pytest.mark.parametrize("reaction", [True, False])
    def test_a_user_id_integration_keeps_automatic_review_available(self, forge: Forge, *, reaction: bool) -> None:
        ticket = reviewer(1)
        ReviewRequestPost.objects.create(
            mr_url=ticket.issue_url, overlay=ticket.overlay, slack_channel_id="C_REVIEW", slack_thread_ts="123.456"
        )
        root: RawAPIDict = {"ts": "123.456"}
        forge.messages = [root]
        if reaction:
            root["reactions"] = [{"name": "eyes", "users": ["UINTEGRATION"], "count": 1}]
        else:
            root["reply_count"] = 1
            forge.messages.append({"ts": "124.000", "user": "UINTEGRATION", "text": "Status update"})
        assert isinstance(schedule_external_review(ticket), Task)


class TestAPersonalInstancePicksUpRecentUntouchedRequests:
    @pytest.fixture(autouse=True)
    def personal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(MODE_SETTING, "personal")

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ({"last_push": datetime(2026, 10, 1, 12, tzinfo=UTC)}, "no push in 14 days"),
            ({"last_push": None}, "push time unreadable"),
            ({"draft": DraftState.DRAFT}, "draft"),
            ({"notes": [{"author": {"username": "colleague"}, "body": "Looking"}]}, "reviewed by someone else"),
            ({"approved_by": ["colleague"]}, "approved"),
        ],
    )
    def test_anything_else_waits(self, forge: Forge, change: dict, reason: str) -> None:
        ticket = reviewer(1)
        forge.logins[ticket.issue_url] = change.pop("asked", ("owner",))
        for name, value in change.items():
            setattr(forge, name, value)

        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == reason
        assert not Task.objects.exists()

    def test_the_owners_own_merge_request_is_never_held_by_the_colleague_window(self, forge: Forge) -> None:
        ticket = reviewer(1)
        forge.author = "owner"
        forge.last_push = datetime(2026, 10, 1, 12, tzinfo=UTC)

        assert isinstance(schedule_external_review(ticket), Task)

    @pytest.mark.parametrize("failure", ["unreadable", "raises"])
    def test_an_unreadable_reviewer_lookup_waits_as_unreadable(self, forge: Forge, failure: str) -> None:
        ticket = reviewer(1)
        if failure == "unreadable":
            forge.logins[ticket.issue_url] = None
        else:
            forge.failures.add(ticket.issue_url)

        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == UNREADABLE_REASON
        assert not Task.objects.exists()

    def test_a_request_to_the_owner_is_reviewed_and_a_new_push_is_reviewed_again(self, forge: Forge) -> None:
        ticket = reviewer(1)
        forge.logins[ticket.issue_url] = ("owner",)
        mint(ticket)
        finish(ticket)
        store_verdict(ticket, head="a" * 40)
        ticket.bind_review_head("a" * 40)
        forge.head = "b" * 40
        forge.notes = [{"author": {"username": "colleague"}, "body": "Looking"}]

        mint(ticket)

    def test_a_new_head_the_forge_cannot_name_waits_as_unreadable(self, forge: Forge) -> None:
        ticket = reviewer(1)
        forge.logins[ticket.issue_url] = ("owner",)
        mint(ticket)
        finish(ticket)
        store_verdict(ticket, head="a" * 40)
        ticket.bind_review_head("a" * 40)
        forge.head = HEAD_SHA_UNREADABLE
        forge.last_push = datetime(2026, 10, 1, 12, tzinfo=UTC)

        assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN
        extra = Ticket.objects.get(pk=ticket.pk).extra
        assert extra[SKIP_REASON_KEY] == UNREADABLE_REASON
        assert SKIP_HEAD_KEY not in extra
