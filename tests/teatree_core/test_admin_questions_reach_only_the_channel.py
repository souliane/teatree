"""Every admin question and card goes to the admin channel, at any hour, and never to one admin's private chat."""

import ast
import datetime as dt
import logging
import zoneinfo
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

import teatree
from teatree.core import notify_targets, send_proxy
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import ConfigSetting, DeferredQuestion, ModeSchedule, OperatorIdentity, Session, Task, Ticket
from teatree.core.notify import NotifyKind, NotifyOptions, notify_user_outcome
from teatree.core.notify_question_drains import (
    ADMIN_CHANNEL_HOLD,
    drain_unmirrored_deferred_questions,
    reask_escalated_questions,
)
from teatree.core.notify_types import NotifyReason
from teatree.core.owner_dm.question_delivery_hold import NIGHT_HOLD, delivery_hold
from teatree.loop.preset_resolution import ACTIVE_SCHEDULE_SETTING
from teatree.types import AdminCardKind
from tests._owner_channel import OWNER_CARD


@pytest.fixture(autouse=True)
def _admin_card_channel_set() -> None:
    """These tests choose the admin card channel themselves, including leaving it unset."""


SRC = Path(teatree.__file__).parent
CHANNEL = "C-ADMIN-FAKE"
ADMIN = "U-ADMIN"
COLLEAGUE = "U-COLLEAGUE"
_PARIS = zoneinfo.ZoneInfo("Europe/Paris")

#: Each producer of an admin card, by the marker its row opens with. A row with any of them and a decision on its
#: card reaches the admin channel whatever the marker says.
PRODUCER_MARKERS = {
    "questions record --decision, default marker (core/management/commands/questions.py)": "public_post:abc123",
    "questions record --decision, own marker (core/management/commands/questions.py)": "my-own-marker:1",
    "blocked step repeated blocker (core/models/repeated_hold.py)": "blocked:42:guard:abcdef012345",
    "raise_card stuck pull request (core/escalation/raise_card.py)": "pending-pr-stuck:42",
    "escalation lift raise_held_card (core/escalation/raise_card.py)": "escalation:42",
    "held pull request wait (core/modelkit/owner_decision.py)": "owner-wait:held-pr:42",
    **{f"admin card kind {kind.name.lower()} (types.py)": f"{kind}42" for kind in AdminCardKind},
}


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.user_id = ADMIN
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000001"}
    backend.fetch_thread_replies.return_value = [{"ts": "1700000000.000001", "text": "ticket header"}]
    backend.get_permalink.return_value = "https://slack.example/archives/C-ADMIN-FAKE/p1700000000000001"
    return backend


def _posted_to(backend: MagicMock) -> list[str]:
    return [call.kwargs["channel"] for call in backend.post_message.call_args_list]


def _card(marker: str = "", **fields: object) -> DeferredQuestion:
    return DeferredQuestion.record(
        "Apply these lessons?", card=OWNER_CARD, composed=True, dedupe_marker=marker, **fields
    )


def _admin_ticket_card() -> DeferredQuestion:
    admin = get_user_model().objects.create_superuser(username="alice", email="", password="unused")
    OperatorIdentity.objects.create(user=admin, platform="github", handle="alice", external_id="123")
    OperatorIdentity.objects.create(user=admin, platform="slack", handle="U-ALICE")
    ticket = Ticket.objects.create(
        overlay="teatree", issue_url="https://github.com/acme/app/issues/70", requested_by="github:alice"
    )
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    return _card(parked_task=task)


def _colleague_route() -> object:
    """An overlay whose route sends a ticket's card to one colleague, the ticket's assignee."""
    route = SimpleNamespace(
        planning_question_recipient=lambda _q, _t, _o: notify_targets.Addressee(COLLEAGUE, is_owner=False)
    )
    return patch.object(notify_targets, "all_overlays", return_value={"teatree": route})


def _colleague_card() -> DeferredQuestion:
    ticket = Ticket.objects.create(overlay="teatree", issue_url="https://github.com/acme/app/issues/71")
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")
    return DeferredQuestion.record(
        "Apply these lessons?",
        card=replace(OWNER_CARD, why="The answer changes what happens next."),
        composed=True,
        dedupe_marker=f"{AdminCardKind.PLANNING}71:route",
        parked_task=task,
    )


class TestEveryProducerReachesTheChannel(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL))
        self.enterContext(patch.object(send_proxy, "_safe_allowlist_check", return_value=True))

    def test_each_producer_marker_with_a_decision_posts_in_the_channel_only(self) -> None:
        for producer, marker in PRODUCER_MARKERS.items():
            with self.subTest(producer=producer):
                DeferredQuestion.objects.all().delete()
                _card(marker)
                backend = _backend()

                delivered, _total = drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

                assert delivered == 1
                assert set(_posted_to(backend)) == {CHANNEL}
                backend.open_dm.assert_not_called()

    def test_a_ticket_card_an_admin_requested_posts_in_the_channel_and_not_in_her_chat(self) -> None:
        _admin_ticket_card()
        backend = _backend()

        drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

        assert set(_posted_to(backend)) == {CHANNEL}
        backend.open_dm.assert_not_called()

    def test_a_card_meant_for_one_colleague_keeps_its_route_with_the_channel_set(self) -> None:
        _colleague_card()
        backend = _backend()

        with _colleague_route():
            drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

        assert _posted_to(backend) == [f"D-{COLLEAGUE}"]


class TestWithNoChannelSet(TestCase):
    def test_an_admin_card_stays_unposted_and_names_why(self) -> None:
        row = _card(f"{AdminCardKind.DREAM_LESSON}1")
        backend = _backend()

        with self.assertLogs("teatree.core.notify_question_drains", level=logging.INFO) as logs:
            delivered, _total = drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

        assert delivered == 0
        backend.post_message.assert_not_called()
        backend.open_dm.assert_not_called()
        assert any(ADMIN_CHANNEL_HOLD in line for line in logs.output)
        row.refresh_from_db()
        assert row.is_pending
        assert delivery_hold(row) == ADMIN_CHANNEL_HOLD

    def test_a_card_for_a_ticket_an_admin_requested_does_not_reach_her_chat(self) -> None:
        _admin_ticket_card()
        backend = _backend()

        drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

        backend.post_message.assert_not_called()

    def test_a_direct_send_of_an_admin_card_is_refused_with_the_named_reason(self) -> None:
        row = _card(f"{AdminCardKind.MERGE_ASK}1")

        outcome = notify_user_outcome(
            "Merge it?",
            kind=NotifyKind.QUESTION,
            idempotency_key="direct-admin-card:1",
            audience=NotifyAudience.ADMIN_QUESTION,
            options=NotifyOptions(backend=_backend(), user_id=ADMIN, question_id=row.pk, linkify=False),
        )

        assert not outcome.sent
        assert outcome.reason is NotifyReason.NO_ADMIN_CHANNEL

    def test_a_card_meant_for_one_colleague_keeps_its_route(self) -> None:
        _colleague_card()
        backend = _backend()

        with _colleague_route(), patch.object(send_proxy, "_safe_allowlist_check", return_value=True):
            drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

        assert _posted_to(backend) == [f"D-{COLLEAGUE}"]


def _at_three_in_the_night() -> object:
    moment = dt.datetime(2026, 10, 12, 3, 0, tzinfo=_PARIS)
    return patch("django.utils.timezone.now", return_value=moment.astimezone(dt.UTC))


@pytest.mark.real_quiet_hours
class TestQuietHoursHoldOnlyPrivateChats(TestCase):
    def setUp(self) -> None:
        ModeSchedule.objects.create(name="standard", timezone="Europe/Paris")
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, "standard")
        self.enterContext(patch.object(send_proxy, "_safe_allowlist_check", return_value=True))

    def test_a_channel_card_posts_at_three_in_the_night(self) -> None:
        row = _card(f"{AdminCardKind.DREAM_LESSON}1")
        backend = _backend()

        with _at_three_in_the_night(), patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL):
            assert delivery_hold(row) == ""
            delivered, _total = drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

        assert delivered == 1
        assert set(_posted_to(backend)) == {CHANNEL}

    def test_a_channel_card_due_a_reminder_gets_it_at_three_in_the_night(self) -> None:
        with _at_three_in_the_night():
            posted_at = timezone.now() - dt.timedelta(hours=3)
        row = _card(f"{AdminCardKind.DREAM_LESSON}1")
        DeferredQuestion.objects.filter(pk=row.pk).update(
            slack_channel=CHANNEL, slack_ts=f"{posted_at.timestamp():.6f}", created_at=posted_at
        )
        backend = _backend()
        backend.fetch_thread_replies.return_value = []

        with _at_three_in_the_night(), patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL):
            bumped, _total = reask_escalated_questions(user_id=ADMIN, backend=backend, now=timezone.now())

        assert bumped == 1
        assert set(_posted_to(backend)) == {CHANNEL}

    def test_a_private_chat_card_still_waits_for_the_morning(self) -> None:
        row = _colleague_card()
        backend = _backend()

        with _at_three_in_the_night(), _colleague_route():
            assert delivery_hold(row) == NIGHT_HOLD
            delivered, _total = drain_unmirrored_deferred_questions(user_id=ADMIN, backend=backend)

        assert delivered == 0
        backend.post_message.assert_not_called()


def _calls(name: str) -> list[tuple[str, ast.Call]]:
    return [
        (str(path.relative_to(SRC)), node)
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == name
    ]


def test_every_card_kind_call_passes_the_decision() -> None:
    without = sorted(
        f"{path}:{node.lineno}" for path, node in _calls("card_kind") if len(node.args) + len(node.keywords) < 2
    )
    assert without == []


def test_one_function_reads_a_question_row_for_its_card_kind() -> None:
    readers = sorted(
        {
            path
            for path, node in _calls("card_kind")
            if node.args and isinstance(node.args[0], ast.Attribute) and node.args[0].attr == "dedupe_marker"
        }
    )
    assert readers == ["types.py"]


def test_one_function_decides_the_quiet_hours_hold() -> None:
    deciders = sorted({path for path, _node in _calls("night_hold_now")})
    assert deciders == ["core/factory/unmirrored_owner_cards.py", "core/notify_question_drains.py"]
    holders = [
        node.lineno for path, node in _calls("blocks_a_merge") if path == "core/owner_dm/question_delivery_hold.py"
    ]
    assert holders == []


def test_one_module_decides_where_a_card_goes() -> None:
    builders = sorted({path for path, _node in _calls("Addressee")})
    assert builders == ["core/notify_targets.py", "owner_asks/planning_questions.py"]
    channel_readers = sorted({path for path, _node in _calls("admin_card_channel")})
    assert channel_readers == [
        "box_probe/critical_workflows.py",
        "core/notify_question_drains.py",
        "core/notify_targets.py",
        "core/owner_dm/admin_post_contract.py",
        "loop/question_binding.py",
        "loop/question_click.py",
        "loops/slack_catchup_job.py",
        "smoke/smoke_ticket.py",
    ]
    ticket_routes = sorted(
        {path for name in ("addressee_for", "resolve_ticket_addressee") for path, _node in _calls(name)}
    )
    assert ticket_routes == [
        "core/notify.py",
        "core/notify_targets.py",
        "operators/onboarding_smoke.py",
    ]
