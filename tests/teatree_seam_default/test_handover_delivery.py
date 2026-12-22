import json
from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import cast

import pytest
from django.core.management import call_command
from django.db import OperationalError
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.handover import claim_handovers
from teatree.core.models import SessionHandover
from teatree.seam_default.overlay import DefaultOverlay

_AUTHOR = "author-A"
_BODY = "Branch 22-handover is pushed; read the diff at https://forge.test/mr/1 and continue the review."
_AGED_FINGERPRINT = "factory-handover-unclaimed"
_UNREADABLE_FINGERPRINT = "factory-handover-unreadable"


@pytest.fixture(autouse=True)
def _author_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("T3_DATA_DIR", raising=False)
    monkeypatch.setenv("T3_LOOP_SESSION_ID", _AUTHOR)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("FACTORY_CLAUDE_STATUSLINE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(
        "teatree.core.management.commands.handover.drive_subagents_to_fast_push", lambda *args, **kwargs: []
    )


def _create(*, to: str = "", body: str = _BODY) -> dict[str, object]:
    stdout = StringIO()
    call_command("handover", "create", to=to, body=body, json_output=True, stdout=stdout, stderr=StringIO())
    return cast("dict[str, object]", json.loads(stdout.getvalue()))


def _age_every_row(by: timedelta) -> None:
    SessionHandover.objects.update(created_at=timezone.now() - by)


@pytest.mark.django_db
class TestDanglingBacklogClaims:
    def test_a_first_write_reports_its_own_count(self) -> None:
        assert _create(body="34 pending")["dangling_backlog_claims"] == ["34 pending"]

    def test_a_second_write_without_a_count_no_longer_reports_the_first_ones(self) -> None:
        _create(body="34 pending")

        report = _create(body="Continue the review of the open merge request.")

        assert report["updated_existing"] is True
        assert report["dangling_backlog_claims"] == []

    def test_a_second_write_reports_only_its_own_new_count(self) -> None:
        _create(body="34 pending")

        report = _create(body="5 remaining")

        assert report["dangling_backlog_claims"] == ["5 remaining"]

    def test_a_duplicate_resend_reports_no_counts(self) -> None:
        _create(body="34 pending")

        report = _create(body="34 pending")

        assert report["payload_appended"] is False
        assert report["dangling_backlog_claims"] == []

    def test_the_row_still_carries_every_byte_written(self) -> None:
        _create(body="34 pending")
        _create(body="5 remaining")

        payload = SessionHandover.objects.get().payload

        assert "34 pending" in payload
        assert "5 remaining" in payload


@pytest.mark.django_db
class TestAnAgedUnclaimedRowIsASignal:
    @staticmethod
    def _signals() -> list[HealthSignal]:
        return [
            signal
            for signal in DefaultOverlay().get_health_signals()
            if signal.fingerprint in {_AGED_FINGERPRINT, _UNREADABLE_FINGERPRINT}
        ]

    def test_one_signal_names_the_count_and_the_oldest_row(self) -> None:
        SessionHandover.objects.create_handover(from_session="old-author", to_session="", payload="older")
        SessionHandover.objects.create_handover(from_session="newer-author", to_session="target-Z", payload="newer")
        SessionHandover.objects.filter(from_session="old-author").update(created_at=timezone.now() - timedelta(days=9))
        SessionHandover.objects.filter(from_session="newer-author").update(
            created_at=timezone.now() - timedelta(hours=30)
        )
        oldest = SessionHandover.objects.get(from_session="old-author")

        (signal,) = self._signals()

        assert signal.fingerprint == _AGED_FINGERPRINT
        assert signal.severity == "warning"
        assert "2 unclaimed" in signal.summary
        assert f"#{oldest.pk}" in signal.summary
        assert "next-session" in signal.summary

    def test_a_young_row_is_not_a_signal(self) -> None:
        _create()
        _age_every_row(timedelta(hours=23))

        assert self._signals() == []

    def test_a_claimed_row_is_not_a_signal(self) -> None:
        _create()
        _age_every_row(timedelta(days=3))
        claim_handovers("third-session")

        assert self._signals() == []

    def test_an_unreadable_table_is_loud_and_leaves_the_other_signals(self, monkeypatch: pytest.MonkeyPatch) -> None:
        other = HealthSignal(fingerprint="factory-other", severity="warning", summary="another", kind="other")
        monkeypatch.setattr("teatree.colleague_review.broadcast_links.health_signals", lambda: [other])

        def unreadable(*_args: object, **_kwargs: object) -> None:
            msg = "no such table: teatree_session_handover"
            raise OperationalError(msg)

        monkeypatch.setattr(SessionHandover.objects, "filter", unreadable)

        signals = DefaultOverlay().get_health_signals()

        assert other in signals
        (unreadable_signal,) = [signal for signal in signals if signal.fingerprint == _UNREADABLE_FINGERPRINT]
        assert "no such table" in unreadable_signal.summary
