"""A card or an alert that is not delivered is one report to the admins' surface, never a private fallback."""

import ast
import inspect
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import teatree
from teatree.core import notify
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import KnownIssue
from teatree.core.notify import NotifyKind, NotifyOptions, NotifyReason, notify_user_outcome
from teatree.messaging.notify_with_fallback import notify_with_fallback
from tests._owner_channel import a_chat_is_set_up
from tests.teatree_core._reporting_surface import Clock, Recorder, open_surface

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

SRC = Path(teatree.__file__).parent


@pytest.fixture
def surface() -> Iterator[tuple[Clock, Recorder]]:
    yield from open_surface()


def _backend(*, post: dict | None = None) -> MagicMock:
    backend = MagicMock()
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.return_value = post or {"ok": True, "ts": "1700000000.000001"}
    backend.get_permalink.return_value = "https://slack.example/p1"
    return backend


def _send(
    key: str, *, backend: MagicMock | None, user_id: str, audience: NotifyAudience = NotifyAudience.ADMIN_ESCALATION
):
    return notify_user_outcome(
        "a card",
        kind=NotifyKind.INFO,
        idempotency_key=key,
        audience=audience,
        options=NotifyOptions(backend=backend, user_id=user_id, requested_push=True),
    )


def _kinds(recorder: Recorder) -> list[tuple[str, str]]:
    return [(event["tags"]["kind"], event["contexts"]["factory"]["subject"]) for event in recorder.events]


class TestAnUndeliveredAlertIsOneReport:
    def test_ninety_nine_cards_with_no_admin_id_give_one_event_and_one_row(
        self, surface: tuple[Clock, Recorder]
    ) -> None:
        _clock, recorder = surface

        outcomes = [_send(f"card-{number}", backend=_backend(), user_id="") for number in range(99)]

        assert {outcome.reason for outcome in outcomes} == {NotifyReason.NO_USER_ID}
        assert _kinds(recorder) == [("admin_alert_undelivered", "dm:no_user_id")]
        assert list(KnownIssue.objects.values_list("fingerprint", flat=True)) == [
            "admin_alert_undelivered:dm:no_user_id"
        ]

    def test_no_messaging_backend_is_reported_with_its_reason(self, surface: tuple[Clock, Recorder]) -> None:
        _clock, recorder = surface

        with (
            a_chat_is_set_up(),
            patch.object(notify, "resolve_owner_dm_backend", return_value=(None, NotifyReason.NO_MESSAGING_BACKEND)),
        ):
            _send("card-1", backend=None, user_id="U-ADMIN")

        assert _kinds(recorder) == [("admin_alert_undelivered", "dm:no_messaging_backend")]

    def test_a_post_slack_refuses_is_reported_as_delivery_failed(self, surface: tuple[Clock, Recorder]) -> None:
        _clock, recorder = surface

        outcome = _send("card-1", backend=_backend(post={"ok": False, "error": "channel_not_found"}), user_id="U-ADMIN")

        assert outcome.reason is NotifyReason.DELIVERY_FAILED
        assert _kinds(recorder) == [("admin_alert_undelivered", "dm:delivery_failed")]

    def test_the_card_key_and_text_never_reach_the_event(self, surface: tuple[Clock, Recorder]) -> None:
        _clock, recorder = surface

        _send("card-with-a-private-key", backend=_backend(), user_id="")

        assert "card-with-a-private-key" not in str(recorder.events)
        assert "a card" not in str(recorder.events)

    @pytest.mark.parametrize("audience", [NotifyAudience.INTERNAL])
    def test_a_notification_that_was_never_meant_to_leave_reports_nothing(
        self, surface: tuple[Clock, Recorder], audience: NotifyAudience
    ) -> None:
        _clock, recorder = surface

        _send("internal-1", backend=_backend(), user_id="U-ADMIN", audience=audience)

        assert recorder.events == []

    def test_an_already_delivered_key_reports_nothing(self, surface: tuple[Clock, Recorder]) -> None:
        _clock, recorder = surface
        backend = _backend()

        assert _send("card-1", backend=backend, user_id="U-ADMIN").sent
        assert _send("card-1", backend=backend, user_id="U-ADMIN").reason is NotifyReason.ALREADY_SENT

        assert recorder.events == []

    def test_a_delivered_card_reports_nothing(self, surface: tuple[Clock, Recorder]) -> None:
        _clock, recorder = surface

        assert _send("card-1", backend=_backend(), user_id="U-ADMIN").sent
        assert recorder.events == []


class TestNoPrivateFallbackForAChannelCard:
    def test_the_fallback_transport_has_no_channel_route_to_carry(self) -> None:
        parameters = set(inspect.signature(notify_with_fallback).parameters)

        assert not parameters & {"factory_wide", "options", "channel"}

    def test_no_factory_wide_sender_goes_through_the_fallback_transport(self) -> None:
        senders = [
            path
            for path in SRC.rglob("*.py")
            if "factory_wide=True" in path.read_text(encoding="utf-8")
            and "notify_with_fallback" in path.read_text(encoding="utf-8")
        ]

        assert senders == []

    def test_cards_are_posted_by_one_path_that_never_names_the_fallback(self) -> None:
        for home in ("core/notify_question_drains.py", "core/owner_dm/card_send.py"):
            assert "notify_with_fallback" not in (SRC / home).read_text(encoding="utf-8")


class TestOneHomeForProblemReports:
    def test_the_old_second_home_of_problem_reports_is_gone(self) -> None:
        assert not (SRC / "core/problem_report.py").exists()
        defined = [
            str(path.relative_to(SRC))
            for path in SRC.rglob("*.py")
            if path != SRC / "core/factory/report.py"
            and any(
                (isinstance(node, ast.FunctionDef) and node.name == "report_problem")
                or (
                    isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "HOURLY" for t in node.targets)
                )
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            )
        ]

        assert defined == []
