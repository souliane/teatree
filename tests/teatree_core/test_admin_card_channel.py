"""A factory-wide card goes to the configured channel; unset, and for a ticket's own card, it stays a private chat."""

import ast
import itertools
import json
import re
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

import teatree
from teatree.core import notify_targets, send_proxy
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import DeferredQuestion, OperatorIdentity, Session, Task, Ticket
from teatree.core.notify import NotifyKind, NotifyOptions, notify_user_outcome
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.core.owner_dm.question_delivery_hold import delivery_hold
from teatree.loop.question_binding import is_question_addressee
from teatree.types import AdminCardKind
from tests._owner_channel import OWNER_CARD
from tests.teatree_core._reporting_surface import open_surface


@pytest.fixture(autouse=True)
def _admin_card_channel_set() -> Iterator[None]:
    """These tests choose the admin card channel themselves, including leaving it unset."""
    return


SRC = Path(teatree.__file__).parent
CHANNEL = "C-ADMIN"


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000001"}
    backend.fetch_thread_replies.return_value = [{"ts": "1700000000.000001", "text": "ticket header"}]
    backend.get_permalink.return_value = "https://slack.example/archives/D-DM/p1700000000000001"
    return backend


def _posted_to(backend: MagicMock) -> list[str]:
    return [call.kwargs["channel"] for call in backend.post_message.call_args_list]


class TestWhereAnAdminCardGoes(TestCase):
    @pytest.fixture(autouse=True)
    def _reporting(self) -> Iterator[None]:
        for _clock, recorder in open_surface():
            self.events = recorder.events
            yield

    def _reported(self) -> list[tuple[str, str]]:
        return [(event["tags"]["kind"], event["contexts"]["factory"]["subject"]) for event in self.events]

    def setUp(self) -> None:
        operator = get_user_model().objects.create_superuser(username="alice", email="", password="unused")
        OperatorIdentity.objects.create(user=operator, platform="github", handle="alice", external_id="123")
        OperatorIdentity.objects.create(user=operator, platform="slack", handle="U-OP")

    @staticmethod
    def _factory_card(marker: str) -> DeferredQuestion:
        return DeferredQuestion.record("Apply these lessons?", card=OWNER_CARD, composed=True, dedupe_marker=marker)

    @staticmethod
    def _ticket_card() -> DeferredQuestion:
        ticket = Ticket.objects.create(
            overlay="teatree", issue_url="https://github.com/acme/app/issues/70", requested_by="github:alice"
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        return DeferredQuestion.record("Which route?", parked_task=task, card=OWNER_CARD, composed=True)

    def test_with_no_channel_set_a_factory_card_opens_no_private_chat(self) -> None:
        card = self._factory_card(f"{AdminCardKind.DREAM_LESSON}1")
        backend = _backend()

        drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert _posted_to(backend) == []
        card.refresh_from_db()
        assert card.is_pending

    def test_each_factory_card_kind_lands_in_the_configured_channel_and_in_no_private_chat(self) -> None:
        for marker in AdminCardKind:
            self._factory_card(f"{marker}1")
        backend = _backend()

        with (
            patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL),
            patch.object(send_proxy, "_safe_allowlist_check", return_value=True),
        ):
            delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert delivered == len(AdminCardKind)
        assert set(_posted_to(backend)) == {CHANNEL}
        backend.open_dm.assert_not_called()
        assert set(DeferredQuestion.objects.values_list("slack_channel", flat=True)) == {CHANNEL}

    def test_a_channel_the_send_check_refuses_keeps_the_cards_pending_with_one_report_an_hour(self) -> None:
        self._factory_card(f"{AdminCardKind.START}1")
        self._factory_card(f"{AdminCardKind.DREAM_LESSON}1")
        backend = _backend()

        with patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL):
            delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert delivered == 0
        assert _posted_to(backend) == []
        assert set(DeferredQuestion.objects.values_list("slack_ts", flat=True)) == {""}
        assert self._reported() == [("admin_card_undeliverable", CHANNEL)]
        assert "Apply these lessons?" not in json.dumps(self.events)

    def test_a_channel_slack_refuses_to_post_in_keeps_the_card_pending_and_reports_it(self) -> None:
        self._factory_card(f"{AdminCardKind.MERGE_ASK}1")
        backend = _backend()
        backend.post_message.return_value = {"ok": False, "error": "not_in_channel"}

        with (
            patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL),
            patch.object(send_proxy, "_safe_allowlist_check", return_value=True),
        ):
            delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert delivered == 0
        assert set(_posted_to(backend)) == {CHANNEL}
        assert DeferredQuestion.objects.get().slack_ts == ""
        assert [subject for _kind, subject in self._reported()] == [CHANNEL]

    def test_a_card_for_a_ticket_an_admin_fed_goes_to_the_channel_not_her_chat(self) -> None:
        self._ticket_card()
        backend = _backend()

        with (
            patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL),
            patch.object(send_proxy, "_safe_allowlist_check", return_value=True),
        ):
            drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert set(_posted_to(backend)) == {CHANNEL}

    def test_an_admin_answers_a_card_in_the_channel_and_nobody_else_does(self) -> None:
        card = self._factory_card(f"{AdminCardKind.MERGE_ASK}1")
        DeferredQuestion.objects.filter(pk=card.pk).update(slack_channel=CHANNEL, slack_ts="100.0")
        card.refresh_from_db()
        backend = _backend()
        backend.user_id = "U_ME"

        with patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL):
            assert is_question_addressee(card, "U-OP", backend)
            assert not is_question_addressee(card, "U-STRANGER", backend)
        assert not is_question_addressee(card, "U-OP", backend)

    @staticmethod
    def _alert(backend: MagicMock, key: str) -> bool:
        return notify_user_outcome(
            "3 tasks have waited over 15 minutes.",
            kind=NotifyKind.INFO,
            idempotency_key=key,
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(backend=backend, user_id="", factory_wide=True),
        ).sent

    def test_a_factory_alert_reaches_the_channel_with_no_user_id_set(self) -> None:
        backend = _backend()

        with (
            patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL),
            patch.object(send_proxy, "_safe_allowlist_check", return_value=True),
        ):
            assert self._alert(backend, "idle-with-pending:1:2026-11-17T10")

        assert _posted_to(backend) == [CHANNEL]

    def test_factory_alerts_with_no_route_at_all_raise_one_report_a_day_and_no_other_log_line(self) -> None:
        backend = _backend()

        with self.assertNoLogs("teatree.core", level="ERROR"):
            assert not self._alert(backend, "idle-with-pending:1:2026-11-17T10")
            assert not self._alert(backend, "idle-with-pending:2:2026-11-17T11")
            assert not self._alert(backend, "shipping-hold:3")

        assert [kind for kind, _subject in self._reported()] == ["admin_alert_unroutable"]
        backend.post_message.assert_not_called()

    def test_the_setting_is_empty_until_someone_sets_it(self) -> None:
        assert notify_targets.admin_card_channel() == ""


def _strings(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def test_one_function_reads_the_card_channel_setting() -> None:
    readers = sorted(str(path.relative_to(SRC)) for path in SRC.rglob("*.py") if "admin_card_channel" in _strings(path))
    assert readers == ["config/registries.py", "config/secret_settings.py", "core/notify_targets.py"]


def test_no_module_names_a_slack_channel_id() -> None:
    channel_id = re.compile(r"^[CGD]0[A-Z0-9]{7,11}$")
    named = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if any(channel_id.match(text) for text in _strings(path))
    )
    assert named == []


def test_one_path_posts_a_card() -> None:
    posters = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "audience=NotifyAudience.ADMIN_QUESTION" in path.read_text(encoding="utf-8")
    )
    assert posters == ["core/owner_dm/card_send.py"]


def test_the_two_hourly_factory_alerts_take_the_factory_wide_route() -> None:
    for alert in ("incidents/idle_with_pending.py", "core/review/shipping_hold_notice.py"):
        assert "factory_wide=True" in (SRC / alert).read_text(encoding="utf-8"), alert


def test_no_module_but_the_reporting_home_imports_the_sentry_client() -> None:
    home = SRC / "core/factory/report.py"
    named = [
        str(path) for path in SRC.rglob("*.py") if path != home and "sentry_sdk" in path.read_text(encoding="utf-8")
    ]
    assert not named


def test_the_card_kinds_doc_has_one_row_per_kind_and_names_no_other_marker() -> None:
    doc = (SRC.parents[1] / "docs" / "intake-asks-before-it-starts.md").read_text(encoding="utf-8")
    table = doc[doc.index("## The factory-wide card kinds") :]
    rows = [line for line in table.splitlines() if line.startswith("| ") and "`" in line]
    assert sorted(line.split("|")[2].strip().strip("`") for line in rows) == sorted(AdminCardKind)


class TestOpenAdminCards(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL))
        self.enterContext(patch.object(send_proxy, "_safe_allowlist_check", return_value=True))

    @staticmethod
    def _cards(count: int, kind: AdminCardKind = AdminCardKind.DREAM_LESSON) -> list[DeferredQuestion]:
        return [
            DeferredQuestion.record(
                f"Apply lesson set {number}?", card=OWNER_CARD, composed=True, dedupe_marker=f"{kind}{number}"
            )
            for number in range(count)
        ]

    @staticmethod
    def _open() -> list[int]:
        return list(DeferredQuestion.objects.exclude(slack_ts="").order_by("pk").values_list("pk", flat=True))

    def test_every_card_of_one_subject_posts_its_own_message_and_buttons_in_one_thread(self) -> None:
        cards = self._cards(5)
        backend = _backend()
        stamps = (f"1700000000.{n:06d}" for n in itertools.count(1))
        backend.post_message.side_effect = lambda **_kwargs: {"ok": True, "ts": next(stamps)}

        drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert self._open() == [card.pk for card in cards]
        root = DeferredQuestion.objects.get(pk=cards[0].pk).slack_ts
        threads = [
            call.kwargs["thread_ts"] for call in backend.post_message.call_args_list if call.kwargs.get("blocks")
        ]
        assert threads == ["", *[root] * (len(cards) - 1)]
        posts = [call.kwargs["blocks"] for call in backend.post_message.call_args_list if call.kwargs.get("blocks")]
        refs = [block["text"]["text"].split(" \u00b7 ")[0] for blocks in posts for block in blocks[:1]]
        assert refs == [f"<@U_ME> ref: question {card.pk}" for card in cards]
        buttons = [[block["accessory"]["text"]["text"] for block in blocks if "accessory" in block] for blocks in posts]
        assert buttons == [["Yes", "No"]] * len(cards)

    def test_a_card_recorded_later_posts_while_five_of_its_kind_are_open(self) -> None:
        self._cards(5)
        drain_unmirrored_deferred_questions(user_id="U_ME", backend=_backend())
        later = DeferredQuestion.record(
            "Apply lesson set 5?", card=OWNER_CARD, composed=True, dedupe_marker=f"{AdminCardKind.DREAM_LESSON}5"
        )

        assert delivery_hold(later) == ""
        drain_unmirrored_deferred_questions(user_id="U_ME", backend=_backend())

        assert later.pk in self._open()

    def test_one_reminder_a_day_names_each_waiting_card_with_its_link(self) -> None:
        self._cards(2)
        backend = _backend()

        drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)
        drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        reminders = [
            call.kwargs["text"]
            for call in backend.post_message.call_args_list
            if "wait for an admin" in call.kwargs["text"]
        ]
        assert len(reminders) == 1
        card_lines = [line for line in reminders[0].splitlines() if line.startswith("- ")]
        link = f"<{backend.get_permalink.return_value}|The widget rollout plan>"
        assert len(card_lines) == 2
        assert all(line.startswith(f"- {link}, asked ") for line in card_lines)
        assert "dream" not in reminders[0]

    def test_no_reminder_when_no_card_waits_in_the_channel(self) -> None:
        backend = _backend()

        drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert not [c for c in backend.post_message.call_args_list if "wait for an admin" in c.kwargs["text"]]
