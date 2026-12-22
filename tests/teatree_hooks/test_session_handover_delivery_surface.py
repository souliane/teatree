# test-path: cross-cutting — drives hooks/scripts/session_handover_pickup.py; no src/teatree/ mirror.
"""The DB is the delivery surface; the mirror is read only when the DB is UNREACHABLE.

The mirror was read whenever the payload came back falsy — which includes the case
where the DB was read perfectly and legitimately returned nothing. That is how one
of four hand-offs arrived: the drain succeeded and returned nothing (all four rows
were addressed to ``"loop-runner"``, claimable by nobody), the mirror's single
``latest.md`` pointer delivered exactly one stale payload, and all four rows stayed
unclaimed.

So the fallback is keyed on the DB being unreachable, never on the answer being
empty — a readable DB that yields nothing delivers nothing, and every mirror
delivery is attributable to a bootstrap rather than to a silent DB miss.
"""

import logging
from pathlib import Path
from unittest import mock

import pytest

import hooks.scripts.session_handover_pickup as pickup
from hooks.scripts.session_start_delivery import StartClaims
from teatree.core.models import SessionHandover

_MIRROR_BODY = "STALE MIRROR PAYLOAD"


@pytest.fixture
def mirror(db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A populated ``latest.md`` mirror the fallback would read."""
    path = tmp_path / "handover" / "latest.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_MIRROR_BODY, encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(
        pickup, "claim_session_handover_from_file", lambda _claims: (path.read_text(encoding="utf-8"), "")
    )
    return path


class TestTheDatabaseIsTheDeliverySurface:
    def test_four_pending_rows_are_all_delivered_and_the_mirror_is_untouched(self, mirror: Path) -> None:
        """Every claimable row is delivered, not only the first."""
        for index in range(4):
            SessionHandover.objects.create_handover(
                from_session=f"author-{index}", to_session="", payload=f"payload-{index}"
            )

        directive = pickup.claim_session_handover("the-fresh-session", StartClaims())

        assert directive is not None
        for index in range(4):
            assert f"payload-{index}" in directive, "every pending hand-off is delivered, not one"
        assert _MIRROR_BODY not in directive
        assert SessionHandover.objects.filter(claimed_at__isnull=True).count() == 0
        assert mirror.is_file(), "a DB delivery must not consume the mirror"

    def test_a_readable_but_empty_database_delivers_nothing(self, mirror: Path) -> None:
        """The mechanism: 'the queue is empty' is an ANSWER, not a reason to read a file."""
        assert pickup.claim_session_handover("the-fresh-session", StartClaims()) is None
        assert mirror.read_text(encoding="utf-8") == _MIRROR_BODY, "the mirror must not be consumed"

    def test_an_unimportable_django_still_bootstraps_off_the_mirror(
        self, mirror: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(pickup, "bootstrap_teatree_django", lambda: False)

        with caplog.at_level(logging.WARNING, logger="teatree.hook_router"):
            directive = pickup.claim_session_handover("the-fresh-session", StartClaims())

        assert directive is not None
        assert _MIRROR_BODY in directive
        assert "unreachable" in caplog.text.lower(), "a mirror delivery is always attributable to an unreachable DB"

    def test_a_raising_drain_still_bootstraps_off_the_mirror(
        self, mirror: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(pickup, "bootstrap_teatree_django", lambda: True)

        with (
            mock.patch("teatree.core.handover.claim_handovers", side_effect=RuntimeError("db is locked")),
            caplog.at_level(logging.WARNING, logger="teatree.hook_router"),
        ):
            directive = pickup.claim_session_handover("the-fresh-session", StartClaims())

        assert directive is not None
        assert _MIRROR_BODY in directive
        assert "db is locked" in caplog.text
