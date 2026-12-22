"""``t3 <overlay> logs search`` reads the saved logs, the admission holds and the overlay's cloud history, redacted."""

import datetime as dt
import io
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.models.signals import post_save
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from teatree.config.log_file import BUDGET_MARKER
from teatree.core.factory.log_search import LogSearchJson, SourceRowJson
from teatree.core.factory.log_sources import LogHit, LogQuery, LogSource, SourceResult, SourceStatus
from teatree.core.gates import privacy_gate
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.signals import _auto_enqueue_task
from teatree.utils.overlay_pin import overlay_pinned
from tests._planted_leaks import HEAD_BEFORE_THE_CUT, PLANTED_LEAKS, REDACT_TERM, straddling_the_cut

NOW = dt.datetime(2026, 11, 27, 7, 0, tzinfo=dt.UTC)
DAY_FILE = "teatree-2026-11-27.log"
GITLAB_TOKEN = next(leak.secret for leak in PLANTED_LEAKS if leak.label == "gitlab token")


@dataclass
class FakeCloud:
    result: SourceResult
    name: str = "cloud_logs"
    queries: list[LogQuery] | None = None

    def search(self, query: LogQuery) -> SourceResult:
        if self.queries is not None:
            self.queries.append(query)
        return self.result


class BrokenCloud:
    name = "cloud_logs"

    def search(self, query: LogQuery) -> SourceResult:
        raise OSError


def cloud_hit(text: str, *, where: str = "worker-0/worker", minute: int = 20) -> LogHit:
    return LogHit(NOW.replace(hour=6, minute=minute), "cloud_logs", where, text)


def statuses(payload: LogSearchJson) -> dict[str, str]:
    return {row["source"]: row["status"] for row in payload["sources"]}


def source_row(payload: LogSearchJson, source: str) -> SourceRowJson:
    return next(row for row in payload["sources"] if row["source"] == source)


def cloud_row(payload: LogSearchJson) -> SourceRowJson:
    return source_row(payload, "cloud_logs")


class _LogSearchCase(TestCase):
    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.data = Path(data.name)
        self.logs = self.data / "example" / "logs"
        self.logs.mkdir(parents=True)
        patcher = patch("teatree.paths.DATA_DIR", self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        redact = patch.object(privacy_gate, "overlay_privacy_rules", return_value=([REDACT_TERM], []))
        redact.start()
        self.addCleanup(redact.stop)
        self.set_cloud(FakeCloud(SourceResult("cloud_logs", SourceStatus.COMPLETE)))
        self.task = self.new_task()

    def new_task(self) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        return Task.objects.create(ticket=ticket, session=session, status=Task.Status.PENDING, phase="coding")

    def set_cloud(self, cloud: LogSource | None) -> None:
        patcher = patch("teatree.core.overlay.OverlayConfig.get_log_history_source", return_value=cloud)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_log(self, lines: list[str], name: str = DAY_FILE) -> Path:
        path = self.logs / name
        path.write_text("".join(f"{line}\n" for line in lines))
        return path

    def hold(self, reason: str, *, at: dt.datetime, task: Task | None = None) -> None:
        with patch("django.utils.timezone.now", return_value=at):
            TaskAttempt.objects.record_admission_hold((task or self.task).pk, reason)

    @contextmanager
    def frozen(self) -> Iterator[None]:
        with patch("django.utils.timezone.now", return_value=NOW):
            yield

    def search(self, *argv: str, expect_exit: int | None = None) -> LogSearchJson:
        out = io.StringIO()
        with self.frozen():
            if expect_exit is None:
                call_command("logs", "search", *argv, "--json", stdout=out, stderr=io.StringIO())
            else:
                with pytest.raises(SystemExit) as stopped:
                    call_command("logs", "search", *argv, "--json", stdout=out, stderr=io.StringIO())
                assert stopped.value.code == expect_exit
        return cast("LogSearchJson", json.loads(out.getvalue()))

    def refusal(self, *argv: str) -> str:
        err = io.StringIO()
        with self.frozen(), pytest.raises(SystemExit) as stopped:
            call_command("logs", "search", *argv, "--json", stdout=io.StringIO(), stderr=err)
        assert stopped.value.code == 2
        return err.getvalue()

    def human(self, *argv: str) -> str:
        out, err = io.StringIO(), io.StringIO()
        with self.frozen():
            call_command("logs", "search", *argv, stdout=out, stderr=err)
        return out.getvalue() + err.getvalue()


class TestEveryHitNamesItsSourceAndUtcTime(_LogSearchCase):
    def test_the_three_sources_are_merged_newest_first(self) -> None:
        self.write_log(["2026-11-27 06:30:00,123 WARNING teatree.core.agent_admission needle in the saved log"])
        self.hold("needle held by the governor", at=NOW.replace(hour=6, minute=45))
        cloud = FakeCloud(SourceResult("cloud_logs", SourceStatus.COMPLETE, (cloud_hit("needle in the cloud"),)))
        self.set_cloud(cloud)

        payload = self.search("--text", "needle")

        assert [(hit["source"], hit["at"]) for hit in payload["hits"]] == [
            ("admission_holds", "2026-11-27T06:45:00.000+00:00"),
            ("saved_logs", "2026-11-27T06:30:00.123+00:00"),
            ("cloud_logs", "2026-11-27T06:20:00.000+00:00"),
        ]
        assert payload["complete"] is True

    def test_a_hold_names_its_task_and_its_reason(self) -> None:
        self.hold("measured occupancy 16 at/over bound 16; settling", at=NOW.replace(hour=6, minute=45))

        (hit,) = self.search("--text", "occupancy")["hits"]

        assert hit["where"] == f"task {self.task.pk}"
        assert hit["text"] == "held: measured occupancy 16 at/over bound 16"

    def test_a_hold_is_found_by_the_task_it_names_and_by_its_repeat_count(self) -> None:
        other = self.new_task()
        self.hold("measured occupancy 16", at=NOW.replace(hour=6, minute=40))
        self.hold("measured occupancy 16", at=NOW.replace(hour=6, minute=45))
        self.hold("measured occupancy 16", at=NOW.replace(hour=6, minute=50), task=other)

        for needle in (f"task {self.task.pk} held", "(x2)"):
            with self.subTest(needle=needle):
                hits = self.search("--text", needle)["hits"]

                assert [(hit["where"], hit["text"]) for hit in hits] == [
                    (f"task {self.task.pk}", "held: measured occupancy 16 (x2)")
                ]

    def test_the_human_view_has_one_line_per_hit_and_one_per_source(self) -> None:
        self.write_log(["2026-11-27 06:30:00,123 WARNING teatree.core.agent_admission needle in the saved log"])

        lines = self.human("--text", "needle").splitlines()

        assert lines[0].startswith("2026-11-27T06:30:00.123+00:00 saved_logs teatree.core.agent_admission ")
        assert [line.split(":")[0] for line in lines[1:]] == ["saved_logs", "admission_holds", "cloud_logs"]


class TestTheWindowAndTheLimitBoundTheOutput(_LogSearchCase):
    def test_only_records_inside_the_window_are_returned(self) -> None:
        self.write_log(
            [
                "2026-11-27 04:59:00,000 INFO a.b before",
                "2026-11-27 06:30:00,000 INFO a.b inside",
                "2026-11-27 06:59:00,000 INFO a.b also inside",
            ]
        )

        payload = self.search("--since", "2h", "--until", "2026-11-27T06:59:30Z")

        assert [hit["text"] for hit in payload["hits"]] == ["INFO also inside", "INFO inside"]

    def test_the_default_window_is_the_last_hour(self) -> None:
        self.write_log(["2026-11-27 05:30:00,000 INFO a.b too old", "2026-11-27 06:30:00,000 INFO a.b recent"])

        assert [hit["text"] for hit in self.search()["hits"]] == ["INFO recent"]

    def test_the_output_never_exceeds_the_limit_and_the_cut_source_is_truncated(self) -> None:
        self.write_log([f"2026-11-27 06:{minute:02d}:00,000 INFO a.b line {minute}" for minute in range(10, 22)])

        payload = self.search("--limit", "5")

        assert [hit["text"] for hit in payload["hits"]] == [f"INFO line {minute}" for minute in range(21, 16, -1)]
        assert statuses(payload)["saved_logs"] == "truncated"
        assert payload["complete"] is False

    def test_the_limit_bounds_the_merged_output_and_marks_every_source_it_cut(self) -> None:
        self.write_log([f"2026-11-27 06:{minute:02d}:00,000 INFO a.b saved {minute}" for minute in (10, 12, 14)])
        cloud_hits = tuple(cloud_hit(f"cloud {minute}", minute=minute) for minute in (11, 13, 15))
        self.set_cloud(FakeCloud(SourceResult("cloud_logs", SourceStatus.COMPLETE, cloud_hits)))

        payload = self.search("--limit", "4")

        assert [hit["text"] for hit in payload["hits"]] == ["cloud 15", "INFO saved 14", "cloud 13", "INFO saved 12"]
        assert statuses(payload) == {
            "saved_logs": "truncated",
            "admission_holds": "complete",
            "cloud_logs": "truncated",
        }

    def test_a_limit_above_the_ceiling_is_refused(self) -> None:
        assert "--limit must be between 1 and 500" in self.refusal("--limit", "501")

    def test_a_window_that_ends_before_it_starts_is_refused(self) -> None:
        assert "--since is after --until" in self.refusal("--since", "30m", "--until", "2h")

    def test_a_time_that_is_neither_iso_nor_relative_is_refused(self) -> None:
        assert "logs search:" in self.refusal("--since", "yesterday-ish")

    def test_a_window_start_before_the_calendar_is_refused(self) -> None:
        for start in ("999999d", "0001-01-01T00:00:00+02:00"):
            with self.subTest(start=start):
                assert "logs search:" in self.refusal("--since", start)

    def test_a_record_spanning_lines_keeps_its_traceback_and_a_huge_line_is_cut(self) -> None:
        self.write_log(
            [
                "2026-11-27 06:30:00,000 ERROR a.b boom",
                "Traceback (most recent call last):",
                '  File "x.py", line 1, in <module>',
                "ValueError: bad",
                f"2026-11-27 06:31:00,000 INFO a.b {'z' * 5000}",
            ]
        )

        cut, traceback = self.search()["hits"]

        assert len(cut["text"]) == 2000
        assert "ValueError: bad" in traceback["text"]

    def test_the_legacy_rotated_files_are_searched_by_their_age(self) -> None:
        legacy = self.write_log(["2026-11-27 06:10:00,000 INFO a.b from the legacy file"], name="teatree.log.1")
        os.utime(legacy, (NOW.timestamp(), NOW.timestamp()))

        assert [hit["text"] for hit in self.search()["hits"]] == ["INFO from the legacy file"]


class TestAHoldIsFoundWhereverItsRepeatsFall(_LogSearchCase):
    def test_a_hold_repeated_after_the_window_is_still_found_inside_it(self) -> None:
        self.hold("needle held", at=NOW.replace(hour=6, minute=0))
        self.hold("needle held", at=NOW.replace(hour=7, minute=30))

        payload = self.search("--text", "needle", "--since", "2026-11-27T06:10:00Z", "--until", "2026-11-27T06:50:00Z")

        assert [(hit["at"], hit["text"]) for hit in payload["hits"]] == [
            ("2026-11-27T06:50:00.000+00:00", "held: needle held (x2)")
        ]
        assert statuses(payload)["admission_holds"] == "complete"

    def test_a_hold_that_ended_before_the_window_or_began_after_it_is_not_found(self) -> None:
        self.hold("needle ended early", at=NOW.replace(hour=5, minute=0), task=self.new_task())
        self.hold("needle begins late", at=NOW.replace(hour=6, minute=55), task=self.new_task())

        payload = self.search("--text", "needle", "--since", "2026-11-27T06:10:00Z", "--until", "2026-11-27T06:50:00Z")

        assert payload["hits"] == []


class TestAZonedWindowReadsTheUtcDayFiles(_LogSearchCase):
    def test_a_window_zoned_away_from_utc_still_reads_the_day_file_its_instants_fall_in(self) -> None:
        self.write_log(["2026-11-27 23:30:00,000 INFO a.b late on the 27th"], name="teatree-2026-11-27.log")
        self.write_log(["2026-11-28 00:30:00,000 INFO a.b early on the 28th"], name="teatree-2026-11-28.log")
        windows = {
            "since east of UTC": ("2026-11-28T01:00:00+02:00", "2026-11-28T03:00:00+02:00"),
            "until west of UTC": ("2026-11-27T18:00:00-05:00", "2026-11-27T20:00:00-05:00"),
        }

        for label, (since, until) in windows.items():
            with self.subTest(label):
                texts = [hit["text"] for hit in self.search("--since", since, "--until", until)["hits"]]

                assert texts == ["INFO early on the 28th", "INFO late on the 27th"]


class TestADayOverItsBudgetIsNeverPresentedAsComplete(_LogSearchCase):
    def test_the_saved_source_is_incomplete_when_its_day_carries_the_budget_marker(self) -> None:
        marker = f"2026-11-27 06:40:00,000 WARNING teatree.config.log_file {BUDGET_MARKER}"
        self.write_log(["2026-11-27 06:30:00,000 INFO a.b kept", marker])

        payload = self.search()

        assert statuses(payload)["saved_logs"] == "incomplete"
        assert payload["complete"] is False

    def test_a_window_that_starts_after_the_marker_is_incomplete_though_it_holds_no_marker(self) -> None:
        marker = f"2026-11-27 05:00:00,000 WARNING teatree.config.log_file {BUDGET_MARKER}"
        self.write_log([marker, "2026-11-27 06:30:00,000 INFO a.b kept"])

        payload = self.search("--since", "1h")

        assert statuses(payload)["saved_logs"] == "incomplete"
        assert payload["complete"] is False

    def test_a_marker_after_the_window_leaves_the_window_complete(self) -> None:
        marker = f"2026-11-27 08:00:00,000 WARNING teatree.config.log_file {BUDGET_MARKER}"
        self.write_log(["2026-11-27 06:30:00,000 INFO a.b kept", marker])

        payload = self.search("--since", "1h", "--until", "2026-11-27T07:00:00Z")

        assert statuses(payload)["saved_logs"] == "complete"


class TestAFileTheSearchCannotReadIsNeverPresentedAsComplete(_LogSearchCase):
    def test_a_day_file_that_cannot_be_opened_makes_the_saved_source_incomplete_and_names_it(self) -> None:
        (self.logs / DAY_FILE).mkdir()

        payload = self.search()

        saved = source_row(payload, "saved_logs")
        assert (saved["status"], saved["detail"]) == ("incomplete", f"{DAY_FILE}: IsADirectoryError")
        assert payload["complete"] is False

    def test_a_day_file_that_vanishes_between_listing_and_reading_is_skipped(self) -> None:
        (self.logs / DAY_FILE).symlink_to(self.logs / "removed-by-another-process")

        payload = self.search()

        assert (statuses(payload)["saved_logs"], payload["hits"]) == ("complete", [])

    def test_a_file_named_like_a_day_log_but_not_a_date_is_not_searched(self) -> None:
        self.write_log(["2026-11-27 06:30:00,000 INFO a.b needle in a notes file"], name="teatree-notes.log")

        payload = self.search("--text", "needle")

        assert (statuses(payload)["saved_logs"], payload["hits"]) == ("complete", [])


class TestTheCloudSourceNeverHidesItsAbsence(_LogSearchCase):
    def test_with_an_overlay_no_install_has_the_cloud_is_unavailable_and_the_other_two_are_returned(self) -> None:
        self.write_log(["2026-11-27 06:30:00,123 WARNING a.b needle saved"])
        self.hold("needle held", at=NOW.replace(hour=6, minute=45))

        with overlay_pinned("no-such-overlay"):
            payload = self.search("--text", "needle", expect_exit=3)

        assert {hit["source"] for hit in payload["hits"]} == {"saved_logs", "admission_holds"}
        assert (cloud_row(payload)["status"], cloud_row(payload)["detail"]) == (
            "unavailable",
            "no overlay to ask: ImproperlyConfigured",
        )

    def test_an_unavailable_cloud_exits_three_and_still_returns_the_other_two(self) -> None:
        self.write_log(["2026-11-27 06:30:00,123 WARNING a.b needle saved"])
        self.hold("needle held", at=NOW.replace(hour=6, minute=45))
        self.set_cloud(FakeCloud(SourceResult("cloud_logs", SourceStatus.UNAVAILABLE, detail="HTTP 403: no grant")))

        payload = self.search("--text", "needle", expect_exit=3)

        assert {hit["source"] for hit in payload["hits"]} == {"saved_logs", "admission_holds"}
        assert payload["complete"] is False
        assert (cloud_row(payload)["status"], cloud_row(payload)["detail"]) == ("unavailable", "HTTP 403: no grant")

    def test_an_overlay_without_cloud_history_reports_it_unavailable(self) -> None:
        self.set_cloud(None)

        payload = self.search(expect_exit=3)

        assert statuses(payload)["cloud_logs"] == "unavailable"

    def test_a_source_that_raises_is_unavailable_names_its_error_and_writes_no_log_line(self) -> None:
        self.set_cloud(BrokenCloud())

        with self.assertNoLogs("teatree.core.factory.log_search", level="INFO"):
            payload = self.search(expect_exit=3)

        assert (cloud_row(payload)["status"], cloud_row(payload)["detail"]) == ("unavailable", "OSError")

    def test_the_cloud_source_is_asked_for_the_window_and_the_text(self) -> None:
        queries: list[LogQuery] = []
        self.set_cloud(FakeCloud(SourceResult("cloud_logs", SourceStatus.COMPLETE), queries=queries))

        self.search("--text", "needle", "--since", "2h", "--limit", "7")

        assert queries == [LogQuery("needle", NOW - dt.timedelta(hours=2), NOW, 7)]


class TestNoSecretOrPersonalDatumLeavesTheCommand(_LogSearchCase):
    def plant_everywhere(self) -> None:
        self.write_log([f"2026-11-27 06:30:00,000 INFO a.b {leak.line}" for leak in PLANTED_LEAKS])
        for leak, minute in zip(PLANTED_LEAKS, range(1, 59), strict=False):
            self.hold(leak.line, at=NOW.replace(hour=6, minute=minute), task=self.new_task())
        cloud_hits = tuple(
            cloud_hit(leak.line, minute=minute) for leak, minute in zip(PLANTED_LEAKS, range(1, 59), strict=False)
        )
        self.set_cloud(FakeCloud(SourceResult("cloud_logs", SourceStatus.COMPLETE, cloud_hits)))

    def test_no_planted_leak_survives_in_the_json_or_the_human_output(self) -> None:
        self.plant_everywhere()

        payload = self.search("--limit", "500")
        rendered = {"json": json.dumps(payload), "human": self.human("--limit", "500")}

        assert len(payload["hits"]) == 3 * len(PLANTED_LEAKS)
        for leak in PLANTED_LEAKS:
            for form, text in rendered.items():
                with self.subTest(leak=leak.label, form=form):
                    assert leak.secret not in text

    def test_no_head_of_a_leak_straddling_the_cut_survives_in_a_saved_log_line(self) -> None:
        for leak in PLANTED_LEAKS:
            with self.subTest(leak=leak.label):
                self.write_log([f"2026-11-27 06:30:00,000 INFO a.b {straddling_the_cut(leak, lead=len('INFO '))}"])

                payload = self.search()
                rendered = json.dumps(payload) + self.human()

                assert len(payload["hits"]) == 1
                assert leak.secret[:HEAD_BEFORE_THE_CUT] not in rendered

    def test_a_needle_found_only_inside_a_secret_returns_no_hit(self) -> None:
        self.plant_everywhere()

        assert self.search("--text", GITLAB_TOKEN[6:14])["hits"] == []

    def test_a_needle_beside_a_secret_still_finds_its_hit_with_the_secret_hidden(self) -> None:
        self.plant_everywhere()

        hits = self.search("--text", "clone with", "--limit", "500")["hits"]

        assert len(hits) == 3
        assert all("glpat-" not in hit["text"] for hit in hits)


class TestASearchCannotConfirmAHiddenValue(_LogSearchCase):
    FRAGMENT = GITLAB_TOKEN[6:14]

    def test_a_fragment_inside_a_secret_repeated_past_the_limit_leaves_saved_logs_complete(self) -> None:
        self.write_log(
            [f"2026-11-27 06:{minute:02d}:00,000 INFO a.b clone with {GITLAB_TOKEN}" for minute in range(10, 13)]
        )

        payload = self.search("--text", self.FRAGMENT, "--limit", "2")

        assert payload["hits"] == []
        assert (source_row(payload, "saved_logs")["status"], source_row(payload, "saved_logs")["detail"]) == (
            "complete",
            "",
        )
        assert payload["complete"] is True

    def test_a_fragment_inside_a_secret_repeated_past_the_limit_leaves_the_holds_complete(self) -> None:
        for minute in range(10, 13):
            self.hold(f"clone with {GITLAB_TOKEN}", at=NOW.replace(hour=6, minute=minute), task=self.new_task())

        payload = self.search("--text", self.FRAGMENT, "--limit", "2")

        assert payload["hits"] == []
        assert (source_row(payload, "admission_holds")["status"], source_row(payload, "admission_holds")["detail"]) == (
            "complete",
            "",
        )
        assert payload["complete"] is True

    def test_matches_hidden_by_redaction_neither_fill_the_limit_nor_push_out_a_visible_hit(self) -> None:
        self.write_log(
            [
                *(f"2026-11-27 06:{minute:02d}:00,000 INFO a.b built {self.FRAGMENT}" for minute in range(10, 13)),
                *(f"2026-11-27 06:{minute:02d}:00,000 INFO a.b clone with {GITLAB_TOKEN}" for minute in range(30, 33)),
            ]
        )

        payload = self.search("--text", self.FRAGMENT, "--limit", "2")

        assert [hit["at"][11:16] for hit in payload["hits"]] == ["06:12", "06:11"]
        assert source_row(payload, "saved_logs")["status"] == "truncated"


class TestASearchWritesNothing(_LogSearchCase):
    def snapshot(self) -> list[tuple[str, int, int]]:
        return sorted(
            (str(path), path.stat().st_mtime_ns, path.stat().st_size) for path in self.data.rglob("*") if path.is_file()
        )

    def test_no_row_is_written_and_no_file_is_touched(self) -> None:
        self.write_log(["2026-11-27 06:30:00,123 WARNING a.b needle saved"])
        self.hold("needle held", at=NOW.replace(hour=6, minute=45))
        before = self.snapshot()

        with CaptureQueriesContext(connection) as queries:
            self.search("--text", "needle")

        written = [q["sql"] for q in queries if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
        assert written == []
        assert self.snapshot() == before
