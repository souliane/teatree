import threading
from unittest.mock import MagicMock

import pytest
from django.contrib.auth import get_user_model

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import OperatorIdentity, Ticket, TicketDmPost, TicketDmThread
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_types import NotifyOptions
from teatree.types import RawAPIDict
from tests.db_alias import run_racing_threads


@pytest.mark.django_db(transaction=True)
class TestTicketFirstSendConcurrency:
    def test_two_first_sends_open_one_card_root(self) -> None:
        owner = get_user_model().objects.create(username="me", is_superuser=True)
        OperatorIdentity.objects.create(user=owner, platform="slack", handle="U_ME")
        ticket = Ticket.objects.create(short_description="Concurrent", requested_by="slack:U_ME")
        backend = MagicMock()
        opened = threading.Barrier(2)
        second_header = threading.Event()
        calls_lock = threading.Lock()
        posted: list[tuple[str, str, str]] = []

        def open_dm(_user_id: str) -> str:
            opened.wait(timeout=10)
            return "D-USER"

        def post_message(*, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
            with calls_lock:
                ts = f"1700000000.{len(posted) + 1:06d}"
                posted.append((text, thread_ts, ts))
                header_count = sum(not entry[1] for entry in posted)
                if not thread_ts and header_count == 2:
                    second_header.set()
            if not thread_ts and header_count == 1:
                second_header.wait(timeout=1)
            return {"ok": True, "ts": ts}

        backend.open_dm.side_effect = open_dm
        backend.post_message.side_effect = post_message
        backend.fetch_thread_replies.side_effect = lambda *, channel, thread_ts: [{"ts": thread_ts}]
        backend.get_permalink.return_value = "https://slack.example/archives/D-USER/p1700000000000001"

        def send(index: int) -> bool:
            return notify_user_outcome(
                f"note {index}",
                kind=NotifyKind.INFO,
                idempotency_key=f"concurrent-ticket-{index}",
                audience=NotifyAudience.ADMIN_QUESTION,
                options=NotifyOptions(backend=backend, user_id="U_ME", ticket_id=ticket.pk),
            ).sent

        outcomes = run_racing_threads(send, 2, timeout=30)
        thread = TicketDmThread.objects.get(ticket=ticket)
        roots = [entry for entry in posted if not entry[1]]

        assert outcomes == [True, True]
        assert len(posted) == 2
        assert len(roots) == 1
        assert "note " in roots[0][0]
        assert thread.root_ts == roots[0][2]
        assert [entry[1] for entry in posted if entry[1]] == [thread.root_ts]

    def test_a_post_of_the_thread_is_recorded_while_a_first_send_holds_it(self) -> None:
        owner = get_user_model().objects.create(username="me", is_superuser=True)
        OperatorIdentity.objects.create(user=owner, platform="slack", handle="U_ME")
        ticket = Ticket.objects.create(short_description="Concurrent", requested_by="slack:U_ME")
        backend = MagicMock()
        backend.open_dm.return_value = "D-USER"
        backend.get_permalink.return_value = ""

        def record_a_post(_index: int) -> None:
            thread = TicketDmThread.objects.get(ticket=ticket)
            TicketDmPost.objects.create(thread=thread, generation=0, channel="D-USER", slack_ts="1700000000.000009")

        def post_message(*, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
            run_racing_threads(record_a_post, 1, timeout=30)
            return {"ok": True, "ts": "1700000000.000001"}

        backend.post_message.side_effect = post_message

        outcome = notify_user_outcome(
            "note",
            kind=NotifyKind.INFO,
            idempotency_key="held-ticket-thread",
            audience=NotifyAudience.ADMIN_QUESTION,
            options=NotifyOptions(backend=backend, user_id="U_ME", ticket_id=ticket.pk),
        )

        assert outcome.sent, outcome.error
        assert TicketDmPost.objects.filter(slack_ts="1700000000.000009").exists()
