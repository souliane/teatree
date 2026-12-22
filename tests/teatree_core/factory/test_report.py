"""``report`` is the one reporting entry: one kind gives one dashboard row and, above a warning, one event."""

from collections.abc import Iterator

import pytest
import sentry_sdk

from teatree.core.factory import report as reporting
from teatree.core.factory.report import ReportKind, Severity, report
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import KnownIssue
from tests.teatree_core._reporting_surface import FAKE_DSN, Recorder, close_surface

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


@pytest.fixture
def delivered() -> Iterator[list[dict]]:
    recorder = Recorder()
    sentry_sdk.init(dsn=FAKE_DSN, transport=recorder)
    reporting._STATE = reporting._State()
    yield recorder.events
    close_surface()


class TestOneKindOneRowOneEvent:
    def test_a_critical_kind_writes_one_row_and_sends_one_fatal_event(self, delivered: list[dict]) -> None:
        report(ReportKind.CLAIM_REFUSED, subject="team/repo", task_id=7, ticket_id=3, phase="coding", overlay="example")

        row = KnownIssue.objects.get()
        assert (row.fingerprint, row.severity, row.kind, row.overlay) == (
            "claim_refused:team/repo",
            Severity.CRITICAL,
            "claim_refused",
            "example",
        )
        [event] = delivered
        assert event["level"] == "fatal"
        assert event["tags"] == {
            "instance": "",
            "overlay": "example",
            "phase": "coding",
            "kind": "claim_refused",
            "severity": "critical",
        }
        assert event["contexts"]["factory"] == {"subject": "team/repo", "task_id": 7, "ticket_id": 3}

    def test_an_error_kind_sends_an_error_event(self, delivered: list[dict]) -> None:
        report(ReportKind.DISK_UNMEASURED, subject="data")

        assert [event["level"] for event in delivered] == ["error"]
        assert KnownIssue.objects.get().severity == Severity.ERROR

    def test_a_warning_kind_writes_the_row_and_sends_no_event(self, delivered: list[dict]) -> None:
        report(FailureKind.OUTAGE)

        assert delivered == []
        assert KnownIssue.objects.get().severity == Severity.WARNING

    def test_the_same_kind_and_subject_is_one_row(self, delivered: list[dict]) -> None:
        report(ReportKind.CLAIM_REFUSED, subject="team/repo")
        report(ReportKind.CLAIM_REFUSED, subject="team/repo")

        assert KnownIssue.objects.count() == 1


class TestReportNeverRaises:
    def test_a_failed_send_is_one_stderr_line_and_a_counter(
        self, delivered: list[dict], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def refuse(_event: dict) -> None:
            msg = "transport down"
            raise RuntimeError(msg)

        monkeypatch.setattr(sentry_sdk, "capture_event", refuse)

        report(ReportKind.CLAIM_REFUSED, subject="team/repo")

        assert reporting.send_failures() == 1
        assert capsys.readouterr().err.count("\n") == 1
        assert KnownIssue.objects.count() == 1

    def test_an_unknown_kind_does_not_raise(self, delivered: list[dict], capsys: pytest.CaptureFixture[str]) -> None:
        report("no_such_kind")

        assert reporting.send_failures() == 1
        assert delivered == []

    def test_a_row_that_cannot_be_written_still_sends_the_event(
        self, delivered: list[dict], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*_args: object, **_kwargs: object) -> None:
            msg = "database locked"
            raise RuntimeError(msg)

        monkeypatch.setattr(reporting, "_record_row", refuse)

        report(ReportKind.DISK_UNMEASURED, subject="data")

        assert len(delivered) == 1
