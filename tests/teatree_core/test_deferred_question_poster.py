"""Tick-level poster: mirror un-mirrored DeferredQuestion rows to Slack.

The headless lane (and the orphaned ``task_repair._escalate_stall`` rows)
record a ``DeferredQuestion`` with no ``slack_ts`` — nobody posts it today.
``drain_unmirrored_deferred_questions`` posts each un-mirrored pending row
to the user's Slack DM and stamps the mirror coordinates so the reply
scanner can later bind a reply. It is idempotent (BotPing dedup + the
``slack_ts != ""`` filter) so re-running a tick never double-posts.
"""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core import notify as notify_module
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import ACTED_NOTICE_KEY
from teatree.core.models import BotPing, DeferredQuestion, IncomingEvent, Session, Task, ThreadBinding, Ticket
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from tests._owner_channel import ADMIN_CHANNEL, OWNER_DECISION, owner_card


def _backend(*, ts: str = "1700000000.000000") -> MagicMock:
    b = MagicMock()
    b.open_dm.return_value = "D-USER"
    b.post_message.return_value = {"ok": True, "ts": ts}
    b.get_permalink.return_value = "https://acme.slack.com/archives/D-USER/p1700000000000000"
    return b


class TestDrainUnmirroredDeferredQuestions(TestCase):
    def test_first_owner_cards_are_not_throttled(self) -> None:
        for index in range(7):
            DeferredQuestion.record(
                f"May I use credential {index}?",
                card=owner_card(AdminDecision.CREDENTIALS, f"Credential {index} is required."),
                composed=True,
            )
        backend = _backend()

        delivered, total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert (delivered, total) == (7, 7)
        assert backend.post_message.call_count == 7

    def test_mirrored_parked_question_binds_its_thread_to_the_ticket(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session)
        question = DeferredQuestion.record("Choose one?", parked_task=task, **OWNER_DECISION)
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            drain_unmirrored_deferred_questions(user_id="U_ME")

        question.refresh_from_db()
        assert ThreadBinding.objects.filter(
            ticket=ticket, channel=question.slack_channel, thread_ts=question.slack_ts
        ).exists()

    def test_a_thread_already_bound_to_another_ticket_never_aborts_the_drain(self) -> None:
        ticket = Ticket.objects.create()
        other = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        ThreadBinding.bind(ticket=other, channel="D1", thread_ts="1700000000.000000")
        question = DeferredQuestion.record("Choose one?", parked_task=task, **OWNER_DECISION)

        with patch.object(notify_module, "messaging_from_overlay", return_value=_backend()):
            drain_unmirrored_deferred_questions(user_id="U_ME")

        question.refresh_from_db()
        assert question.slack_ts == "1700000000.000000"
        assert ThreadBinding.objects.get(channel="D1", thread_ts="1700000000.000000").ticket_id == other.pk

    def test_posts_unmirrored_and_stamps_mirror_coordinates(self) -> None:
        question = DeferredQuestion.record("Which DB host?", session_id="s", **OWNER_DECISION)
        assert question.slack_ts == ""
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            delivered, total = drain_unmirrored_deferred_questions(user_id="U_ME")

        assert (delivered, total) == (1, 1)
        question.refresh_from_db()
        assert question.slack_channel == ADMIN_CHANNEL
        assert question.slack_ts == "1700000000.000000"
        assert BotPing.objects.filter(
            idempotency_key=f"mirror-deferred-question:{question.stable_notify_ref}",
            status=BotPing.Status.SENT,
        ).exists()

    def test_idempotent_skips_already_mirrored_row(self) -> None:
        DeferredQuestion.record("Which DB host?", session_id="s", **OWNER_DECISION)
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            drain_unmirrored_deferred_questions(user_id="U_ME")
            _mirrored, total = drain_unmirrored_deferred_questions(user_id="U_ME")

        assert total == 0
        assert backend.post_message.call_count == 1

    def test_injected_backend_delivers_without_overlay_resolution(self) -> None:
        # F2: the global-tick poster is handed an explicit backend so it delivers
        # even with no ``T3_OVERLAY_NAME`` — no overlay resolution needed.
        question = DeferredQuestion.record("Which DB host?", session_id="s", **OWNER_DECISION)
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=None):
            delivered, total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert (delivered, total) == (1, 1)
        backend.post_message.assert_called_once()
        question.refresh_from_db()
        assert question.slack_ts == "1700000000.000000"

    def test_internal_audience_row_is_not_dmed(self) -> None:
        # Phase 2: an INTERNAL escalation (repair-loop / dispatch health) is
        # excluded from the mirror poster, so it never DMs the owner.
        DeferredQuestion.record(
            "Repair-loop stall on ticket 1",
            session_id="s",
        )
        backend = _backend()
        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            delivered, total = drain_unmirrored_deferred_questions(user_id="U_ME")
        assert (delivered, total) == (0, 0)
        backend.post_message.assert_not_called()

    def test_owner_question_row_is_still_dmed(self) -> None:
        # The owner-audience row alongside an internal one is the only one posted.
        owner = DeferredQuestion.record(
            "Owner decision?",
            session_id="s",
            card=owner_card(AdminDecision.CREDENTIALS, "no stored token"),
            composed=True,
        )
        DeferredQuestion.record(
            "internal stall",
            session_id="s",
        )
        backend = _backend()
        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            delivered, total = drain_unmirrored_deferred_questions(user_id="U_ME")
        assert (delivered, total) == (1, 1)
        backend.post_message.assert_called_once()
        owner.refresh_from_db()
        assert owner.slack_ts == "1700000000.000000"

    def test_answered_row_is_not_posted(self) -> None:
        question = DeferredQuestion.record("Which DB host?", session_id="s", **OWNER_DECISION)
        question.apply_answer("postgres-1", resolved_via="local")
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            delivered, total = drain_unmirrored_deferred_questions(user_id="U_ME")

        assert (delivered, total) == (0, 0)
        backend.post_message.assert_not_called()


class TestMirrorIsPostedAtThreadRoot(TestCase):
    """The mirror never nests under the owner's active DM thread.

    The stamped ``slack_ts`` is the reply-binding identity: a Slack reply
    carries its thread ROOT's ts, so a mirror posted one level down inside the
    conversation the owner happened to be in records a ts no reply can name.
    """

    def test_posts_at_root_even_mid_conversation(self) -> None:
        IncomingEvent.objects.create(
            source=IncomingEvent.Source.SLACK,
            channel_ref="D-USER",
            thread_ref="1699999999.000000",
            idempotency_key="slack:Ev-owner-thread",
        )
        question = DeferredQuestion.record("Which DB host?", session_id="s", **OWNER_DECISION)
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert backend.post_message.call_args.kwargs["thread_ts"] == ""
        question.refresh_from_db()
        assert question.slack_ts == "1700000000.000000"


class TestAWithdrawnCardLosesItsButtons(TestCase):
    def test_a_dismissed_posted_card_is_updated_once_to_say_so_without_buttons(self) -> None:
        question = DeferredQuestion.record("Choose one?", **OWNER_DECISION)
        DeferredQuestion.objects.filter(pk=question.pk).update(
            slack_ts="1700000000.000001", slack_channel=ADMIN_CHANNEL
        )
        question.refresh_from_db()
        question.mark_stale("the factory settled it", resolver_id="test")
        backend = _backend()

        DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()
        DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()

        backend.update_message.assert_called_once()
        update = backend.update_message.call_args.kwargs
        assert (update["channel"], update["ts"]) == (ADMIN_CHANNEL, "1700000000.000001")
        assert "no longer needs an answer" in update["text"]
        assert not [block for block in update["blocks"] if "accessory" in block or block.get("type") == "actions"]


class TestACardSettledByRecordedRulesIsAnnouncedOnce(TestCase):
    def test_the_poster_sends_the_acted_line_once_to_the_admin_channel(self) -> None:
        question = DeferredQuestion.record("Choose one?", card=owner_card(AdminDecision.ARCHITECTURE), composed=True)
        question.apply_delegated("Yes", actor="card-composer", rule="their rule settles it", evidence={})
        question.refresh_from_db()
        line = "Decided without asking, because their rule settles it: the widget rollout plan, Yes. I go ahead."
        DeferredQuestion.objects.filter(pk=question.pk).update(evidence={**question.evidence, ACTED_NOTICE_KEY: line})
        backend = _backend()

        DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()
        DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()

        head = line.split(". ", maxsplit=1)[0]
        posted = [call.kwargs for call in backend.post_message.call_args_list if head in call.kwargs["text"]]
        assert [call["channel"] for call in posted] == [ADMIN_CHANNEL]
