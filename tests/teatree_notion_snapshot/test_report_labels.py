"""Human-readable snapshot reports describe the coverage their captures establish."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from django.core.management import call_command

from teatree.notion_snapshot.store import PendingCapture, SnapshotStore, default_store_root

_ROOT = "2222cafe-2222-8222-8afe-2222cafe2222"
_CHILD = "2222cafe-2222-8222-8afe-2222cafe2223"
_BASELINE = datetime(2026, 8, 1, tzinfo=UTC)
_END = _BASELINE + timedelta(days=3)


@pytest.fixture
def capture_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
    store = SnapshotStore(default_store_root())
    store.record(PendingCapture(_ROOT, "Root", "Root", "", "api", _BASELINE, (_CHILD,)))
    store.record(PendingCapture(_CHILD, "Recorded body", "", "", "api", _BASELINE + timedelta(days=1)))


def _report(fmt: str, capsys: pytest.CaptureFixture[str]) -> str:
    with pytest.raises(SystemExit) as result:
        call_command("notion", "diff", _ROOT, since=_BASELINE.isoformat(), until=_END.isoformat(), output_format=fmt)
    assert result.value.code == 0
    return capsys.readouterr().out


@pytest.mark.usefixtures("capture_history")
class TestCaptureLabels:
    @pytest.mark.parametrize("fmt", ["html", "text"])
    def test_an_untitled_capture_without_a_baseline_is_still_a_capture(
        self, fmt: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = _report(fmt, capsys)
        assert _CHILD in report
        assert "oldest capture held" in report
        assert "never captured" not in report

    def test_text_shows_the_requested_end_even_when_the_last_capture_was_earlier(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = _report("text", capsys)
        assert _END.isoformat() in report
        assert _BASELINE.isoformat() in report
