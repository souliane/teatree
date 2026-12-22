"""Integration tests for the read-only structured-search queries.

Each test builds real rows via the factories and asserts the actual filtered
result of the query function — the manager reuse (overlay scoping, in-flight,
resolve) is exercised end to end against the test DB, not mocked.
"""

import datetime as dt
import json
import logging
from pathlib import Path
from typing import ClassVar

import pytest
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.models import IncomingEvent, PullRequest, SelfImproveFiring, Task, Ticket
from teatree.mcp import search
from teatree.mcp.search import CappedLimit
from tests.factories import (
    IncomingEventFactory,
    PullRequestFactory,
    ReplyDispatchFactory,
    SessionFactory,
    TaskFactory,
    TicketFactory,
    WorktreeFactory,
)
from tests.void_merge_fixtures import MERGED_SHA, PR_URL, landed_ticket, void_pr


class TestCapped:
    def test_non_positive_falls_back_to_default(self) -> None:
        assert search._capped(0, 50) == 50
        assert search._capped(-7, 20) == 20

    def test_in_range_limit_passes_through(self) -> None:
        assert search._capped(10, 50) == 10

    def test_oversized_limit_is_clamped_to_max(self) -> None:
        assert search._capped(10_000, 50) == search._MAX_LIMIT


class TestCappedLimit:
    """The directly-imported ``CappedLimit`` named tuple pairs the cap with its clamp flag."""

    def test_fields_are_positional_limit_then_truncated(self) -> None:
        cap = CappedLimit(limit=200, truncated=True)
        assert cap.limit == 200
        assert cap.truncated is True
        # NamedTuple positional contract: (limit, truncated).
        assert tuple(cap) == (200, True)


class TestCappedPage:
    """The clamp reports truncation instead of silently dropping rows (F9.4)."""

    def test_over_limit_request_reports_truncated_and_logs(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="teatree.mcp.search"):
            page = search._capped_page(500, 50)
        assert page.limit == search._MAX_LIMIT
        assert page.truncated is True
        assert "exceeds" in caplog.text
        assert "500" in caplog.text

    def test_in_range_request_is_not_truncated_and_is_silent(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="teatree.mcp.search"):
            page = search._capped_page(10, 50)
        assert page == search.CappedLimit(limit=10, truncated=False)
        assert caplog.text == ""

    def test_non_positive_falls_back_without_truncation(self) -> None:
        # Falling back to the default withheld no rows the caller asked for, so it is not
        # a truncation — only an over-_MAX_LIMIT request drops requested rows.
        page = search._capped_page(0, 50)
        assert page == search.CappedLimit(limit=50, truncated=False)

    def test_at_max_boundary_is_not_truncated(self) -> None:
        page = search._capped_page(search._MAX_LIMIT, 50)
        assert page.limit == search._MAX_LIMIT
        assert page.truncated is False


class TestTicketSearch(TestCase):
    def test_overlay_scope_excludes_unowned_empty_overlay(self) -> None:
        mine = TicketFactory(overlay="t3-teatree", issue_url="https://x/issues/1")
        legacy = TicketFactory(overlay="", issue_url="https://x/issues/2")
        TicketFactory(overlay="other-overlay", issue_url="https://x/issues/3")

        ids = {row["id"] for row in search.ticket_search(overlay="t3-teatree")}

        assert ids == {mine.pk}
        assert legacy.pk not in ids

    def test_filters_by_state(self) -> None:
        coded = TicketFactory(state=Ticket.State.CODED, issue_url="https://x/issues/10")
        TicketFactory(state=Ticket.State.MERGED, issue_url="https://x/issues/11")

        rows = search.ticket_search(state=Ticket.State.CODED)

        assert [row["id"] for row in rows] == [coded.pk]
        assert rows[0]["state"] == Ticket.State.CODED

    def test_filters_by_kind_and_role(self) -> None:
        target = TicketFactory(
            kind=Ticket.Kind.FIX,
            role=Ticket.Role.REVIEWER,
            issue_url="https://x/issues/20",
        )
        TicketFactory(kind=Ticket.Kind.FEATURE, role=Ticket.Role.AUTHOR, issue_url="https://x/issues/21")

        rows = search.ticket_search(kind=Ticket.Kind.FIX, role=Ticket.Role.REVIEWER)

        assert [row["id"] for row in rows] == [target.pk]

    def test_text_matches_url_description_and_context(self) -> None:
        by_url = TicketFactory(issue_url="https://x/issues/needle-30")
        by_desc = TicketFactory(short_description="a needle in the desc", issue_url="https://x/issues/31")
        by_ctx = TicketFactory(context="buried needle here", issue_url="https://x/issues/32")
        TicketFactory(short_description="unrelated", issue_url="https://x/issues/33")

        ids = {row["id"] for row in search.ticket_search(text="needle")}

        assert ids == {by_url.pk, by_desc.pk, by_ctx.pk}

    def test_in_flight_excludes_delivered_and_ignored(self) -> None:
        live = TicketFactory(state=Ticket.State.WORK_STARTED, issue_url="https://x/issues/40")
        TicketFactory(state=Ticket.State.DELIVERED, issue_url="https://x/issues/41")
        TicketFactory(state=Ticket.State.IGNORED, issue_url="https://x/issues/42")

        ids = {row["id"] for row in search.ticket_search(in_flight=True)}

        assert ids == {live.pk}

    def test_orders_newest_first_and_caps_limit(self) -> None:
        created = [TicketFactory(issue_url=f"https://x/issues/5{n}") for n in range(5)]

        rows = search.ticket_search(limit=2)

        assert [row["id"] for row in rows] == [created[-1].pk, created[-2].pk]


class TestWorktreeStatus(TestCase):
    def test_by_ticket_reference_resolves_pk(self) -> None:
        ticket = TicketFactory(issue_url="https://x/issues/60")
        worktree = WorktreeFactory(ticket=ticket)
        WorktreeFactory()  # unrelated worktree on a different ticket

        rows = search.worktree_status(ticket=str(ticket.pk))

        assert [row["id"] for row in rows] == [worktree.pk]
        assert rows[0]["ticket_number"] == ticket.ticket_number

    def test_by_bare_issue_number(self) -> None:
        ticket = TicketFactory(issue_url="https://gitlab.com/souliane/teatree/-/issues/466")
        worktree = WorktreeFactory(ticket=ticket)

        rows = search.worktree_status(ticket="466")

        assert [row["id"] for row in rows] == [worktree.pk]

    def test_unknown_ticket_returns_empty(self) -> None:
        assert search.worktree_status(ticket="999999") == []

    def test_active_only_excludes_delivered_ticket_worktrees(self) -> None:
        live = WorktreeFactory(ticket=TicketFactory(state=Ticket.State.WORK_STARTED, issue_url="https://x/issues/70"))
        WorktreeFactory(ticket=TicketFactory(state=Ticket.State.DELIVERED, issue_url="https://x/issues/71"))

        ids = {row["id"] for row in search.worktree_status(active_only=True)}

        assert ids == {live.pk}


class TestPrForTicket(TestCase):
    def test_returns_all_prs_for_ticket_newest_first(self) -> None:
        ticket = TicketFactory(issue_url="https://x/issues/80")
        first = PullRequestFactory(ticket=ticket)
        second = PullRequestFactory(ticket=ticket)
        PullRequestFactory(ticket=TicketFactory(issue_url="https://x/issues/81"))  # other ticket

        rows = search.pr_for_ticket(ticket=str(ticket.pk))

        assert [row["id"] for row in rows] == [second.pk, first.pk]
        assert rows[0]["state"] == PullRequest.State.OPEN

    def test_unknown_ticket_returns_empty(self) -> None:
        assert search.pr_for_ticket(ticket="999999") == []

    def test_a_voided_merge_is_reported_on_its_row_in_one_query(self) -> None:
        ticket = landed_ticket()
        PullRequestFactory(
            ticket=ticket, url="https://gitlab.com/example-org/example-repo/-/merge_requests/43", iid="43"
        )
        void = void_pr()

        with self.assertNumQueries(3):
            rows = search.pr_for_ticket(ticket=str(ticket.pk))

        voided = next(row for row in rows if row["url"] == PR_URL)
        other = next(row for row in rows if row["url"] != PR_URL)
        assert voided["state"] == PullRequest.State.CLOSED
        assert voided["merge_void"] == {
            "reason": void.reason,
            "actor": "alice",
            "voided_at": void.voided_at.isoformat(),
            "merged_sha": MERGED_SHA,
            "content_head": void.content_head,
            "default_branch": "main",
            "default_tip": void.default_tip,
            "changed_paths": ["src/a.py", "src/b.py"],
        }
        assert other["merge_void"] is None


class TestLoopStats(TestCase):
    def test_counts_tasks_by_status(self) -> None:
        TaskFactory(status=Task.Status.PENDING)
        TaskFactory(status=Task.Status.PENDING)
        TaskFactory(status=Task.Status.CLAIMED)
        TaskFactory(status=Task.Status.COMPLETED)
        TaskFactory(status=Task.Status.FAILED)

        stats = search.loop_stats()

        assert stats["tasks"] == {"pending": 2, "claimed": 1, "completed": 1, "failed": 1}

    def test_overlay_scopes_task_counts(self) -> None:
        TaskFactory(status=Task.Status.PENDING)  # default overlay t3-teatree
        other_ticket = TicketFactory(overlay="other", issue_url="https://x/issues/90")
        other_session = SessionFactory(ticket=other_ticket, overlay="other")
        TaskFactory(status=Task.Status.PENDING, ticket=other_ticket, session=other_session)

        scoped = search.loop_stats(overlay="t3-teatree")

        assert scoped["overlay"] == "t3-teatree"
        assert scoped["tasks"]["pending"] == 1

    def test_dead_letter_counts_exhausted_dispatches(self) -> None:
        ReplyDispatchFactory(dead=True)
        ReplyDispatchFactory(dead=True)
        ReplyDispatchFactory()  # sent, not dead-lettered

        assert search.loop_stats()["dead_letter"] == 2


class TestTelemetryRows(TestCase):
    ROWS: ClassVar[dict[str, dict]] = {
        "admission": {
            "cause": "load",
            "pressure": 0.5,
            "band": "full",
            "admit": True,
            "reason": "admitting up to 3 — signals healthy",
            "lane": "loop",
        },
        "decision": {
            "kind": "option",
            "fingerprint": "0123456789abcdef",
            "mode": "assess",
            "used": "llm",
            "llm_choice": 2,
            "model_choice": 1,
            "model_probability": 0.97,
            "model_confidence": 0.94,
            "input_tokens": 612,
            "llm_ms": 2100,
            "model_ms": 3300,
            "error": "",
            "skipped": False,
            "cut": False,
        },
        "factory": {
            "kind": "task_failed",
            "cause": "landing_unverified",
            "severity": "warn",
            "count": 1,
            "incident_id": "0123456789abcdef",
        },
        "gate": {"trace_id": "1" * 32, "span_id": "1" * 16, "gate": "plan_gate", "decision": "deny", "rule": "blocked"},
        "lifecycle": {
            "kind": "task.failed",
            "entity_id": 7,
            "ticket_id": 11,
            "task_id": 3,
            "cause": "landing_unverified",
        },
        "skill": {
            "ticket_id": 11,
            "task_id": 3,
            "attempt_id": 5,
            "status": "missing",
            "requested_count": 1,
            "missing_count": 1,
            "requested": ["t3:code"],
            "missing": ["t3:code"],
        },
    }

    @pytest.fixture(autouse=True)
    def _otel_folder(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path))
        self.otel = tmp_path / "otel"
        self.otel.mkdir()
        yesterday = dt.datetime.now(tz=dt.UTC).date() - dt.timedelta(days=1)
        for stream in self.ROWS:
            (self.otel / f"{stream}-{yesterday.isoformat()}.jsonl").touch()

    def _write(self, stream: str, **fields: object) -> None:
        now = dt.datetime.now(tz=dt.UTC)
        row = {"epoch": int(now.timestamp()) - 5, **self.ROWS[stream], **fields}
        with (self.otel / f"{stream}-{now.date().isoformat()}.jsonl").open("a") as sink:
            sink.write(json.dumps(row) + "\n")

    def test_every_stream_returns_its_rows_with_their_completeness(self) -> None:
        for stream in self.ROWS:
            self._write(stream)

        for stream in self.ROWS:
            with self.subTest(stream=stream):
                result = search.telemetry_rows(stream=stream)

                assert result["stream"] == stream
                assert result["complete"] is True
                assert len(result["rows"]) == 1

    def test_ticket_id_keeps_only_that_tickets_rows(self) -> None:
        for stream in ("lifecycle", "skill"):
            self._write(stream)
            self._write(stream, ticket_id=12)

            with self.subTest(stream=stream):
                rows = search.telemetry_rows(stream=stream, ticket_id=12)["rows"]

                assert [row["ticket_id"] for row in rows] == [12]

    def test_a_ticket_filter_on_a_stream_without_tickets_is_refused(self) -> None:
        for stream in ("admission", "decision", "factory", "gate", "firings"):
            with self.subTest(stream=stream), pytest.raises(ToolError, match="no ticket_id"):
                search.telemetry_rows(stream=stream, ticket_id=11)

    def test_an_unknown_stream_is_refused(self) -> None:
        with pytest.raises(ToolError, match="unknown stream"):
            search.telemetry_rows(stream="weather")

    def test_a_window_over_the_retention_is_refused_not_read_short(self) -> None:
        self._write("lifecycle")

        result = search.telemetry_rows(stream="lifecycle", hours=24 * 8)

        assert (result["rows"], result["complete"], result["reason"]) == ([], False, "otel_window_exceeds_retention")

    def test_a_damaged_line_keeps_the_valid_rows_and_says_it_is_incomplete(self) -> None:
        self._write("lifecycle")
        self._write("lifecycle", cause="not-a-cause")

        result = search.telemetry_rows(stream="lifecycle")

        assert len(result["rows"]) == 1
        assert (result["complete"], result["reason"]) == (False, "otel_malformed")

    def test_firings_are_the_unresolved_ones(self) -> None:
        for key, resolved_at in (("open", None), ("closed", dt.datetime.now(tz=dt.UTC))):
            SelfImproveFiring.objects.create(
                detector="lifecycle_incident", dedup_key=key, state_hash="h", severity="warn", resolved_at=resolved_at
            )

        result = search.telemetry_rows(stream="firings")

        assert [row["dedup_key"] for row in result["rows"]] == ["open"]
        assert result["complete"] is True


class TestTicketGet(TestCase):
    def test_resolves_by_pk_and_returns_detail(self) -> None:
        ticket = TicketFactory(issue_url="https://x/issues/500", short_description="detail me")

        row = search.ticket_get(ticket=str(ticket.pk))

        assert row["id"] == ticket.pk
        assert row["short_description"] == "detail me"
        assert row["visited_phases"] == []

    def test_resolves_by_bare_issue_number(self) -> None:
        ticket = TicketFactory(issue_url="https://gitlab.com/souliane/teatree/-/issues/501")

        row = search.ticket_get(ticket="501")

        assert row["id"] == ticket.pk

    def test_surfaces_visited_phases_from_the_session_ledger(self) -> None:
        ticket = TicketFactory(issue_url="https://x/issues/502")
        SessionFactory(ticket=ticket, visited_phases=["scoping", "planning"])

        row = search.ticket_get(ticket=str(ticket.pk))

        assert row["visited_phases"] == ["scoping", "planning"]

    def test_unknown_ticket_returns_empty_dict(self) -> None:
        assert search.ticket_get(ticket="999999") == {}


class TestTicketList(TestCase):
    def test_filters_by_state(self) -> None:
        coded = TicketFactory(state=Ticket.State.CODED, issue_url="https://x/issues/510")
        TicketFactory(state=Ticket.State.MERGED, issue_url="https://x/issues/511")

        rows = search.ticket_list(state=Ticket.State.CODED)

        assert [row["id"] for row in rows] == [coded.pk]

    def test_in_flight_excludes_delivered(self) -> None:
        live = TicketFactory(state=Ticket.State.WORK_STARTED, issue_url="https://x/issues/512")
        TicketFactory(state=Ticket.State.DELIVERED, issue_url="https://x/issues/513")

        ids = {row["id"] for row in search.ticket_list(in_flight=True)}

        assert ids == {live.pk}

    def test_overlay_scopes_the_list(self) -> None:
        mine = TicketFactory(overlay="t3-teatree", issue_url="https://x/issues/514")
        TicketFactory(overlay="other-overlay", issue_url="https://x/issues/515")

        ids = {row["id"] for row in search.ticket_list(overlay="t3-teatree")}

        assert mine.pk in ids


class TestTaskList(TestCase):
    def test_filters_by_status(self) -> None:
        pending = TaskFactory(status=Task.Status.PENDING)
        TaskFactory(status=Task.Status.COMPLETED)

        rows = search.task_list(status=Task.Status.PENDING)

        assert [row["id"] for row in rows] == [pending.pk]
        assert rows[0]["status"] == Task.Status.PENDING

    def test_phase_filter_accepts_any_spelling(self) -> None:
        review = TaskFactory(phase="review")
        TaskFactory(phase="coding")

        ids = {row["id"] for row in search.task_list(phase="reviewing")}

        assert ids == {review.pk}

    def test_scopes_to_a_ticket_reference(self) -> None:
        ticket = TicketFactory(issue_url="https://x/issues/520")
        mine = TaskFactory(ticket=ticket)
        TaskFactory()  # a task on a different ticket

        rows = search.task_list(ticket=str(ticket.pk))

        assert [row["id"] for row in rows] == [mine.pk]

    def test_serializes_ticket_number_and_subject(self) -> None:
        ticket = TicketFactory(issue_url="https://x/issues/521", short_description="do the thing")
        TaskFactory(ticket=ticket, phase="coding")

        row = search.task_list(ticket=str(ticket.pk))[0]

        assert row["ticket_number"] == ticket.ticket_number
        assert row["phase"] == "coding"
        assert row["subject"]

    def test_unknown_ticket_returns_empty(self) -> None:
        assert search.task_list(ticket="999999") == []


class TestIncomingEventRecent(TestCase):
    def test_orders_newest_first_and_caps_limit(self) -> None:
        events = [IncomingEventFactory() for _ in range(4)]

        rows = search.incoming_event_recent(limit=2)

        assert [row["id"] for row in rows] == [events[-1].pk, events[-2].pk]

    def test_filters_by_source(self) -> None:
        slack = IncomingEventFactory(source=IncomingEvent.Source.SLACK)
        IncomingEventFactory(source=IncomingEvent.Source.GITLAB)

        rows = search.incoming_event_recent(source=IncomingEvent.Source.SLACK)

        assert [row["id"] for row in rows] == [slack.pk]

    def test_unprocessed_only_excludes_processed(self) -> None:
        pending = IncomingEventFactory()
        processed = IncomingEventFactory()
        processed.mark_processed()

        ids = {row["id"] for row in search.incoming_event_recent(unprocessed_only=True)}

        assert ids == {pending.pk}
