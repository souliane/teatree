# test-path: cross-cutting — drives the Slack answer loop through core models and its sibling card helpers.
"""The owner's reply on a withdrawn or answered card reaches the coordinator; it is never sent away with a note."""

from django.test import TestCase

from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import DeferredQuestion, PendingChatInjection, Task
from tests._owner_channel import OWNER_SLACK_ID
from tests._thread_card_kit import Backend, open_card, owner_event, run_cycle

_NOTE = "no longer waiting"


def _withdrawn(ts: str) -> DeferredQuestion:
    card = open_card(ts)
    card.mark_stale("the subject ticket is merged", resolver_id="subject_terminal")
    return card


def _notes(backend: Backend) -> list[str]:
    return [text for _channel, _ts, text in backend.replies if _NOTE in text]


class TestTheOwnerRepliesOnAWithdrawnCard(TestCase):
    def test_a_reply_in_its_thread_goes_to_the_coordinator(self) -> None:
        _withdrawn("500.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["500.2"] = {"ts": "500.2", "thread_ts": "500.1"}
        backend.thread_replies["500.1"] = [{"ts": "500.1"}]
        reply = owner_event(backend, ts="500.2", root="500.1", text="Approve, please go ahead")
        assert reply is not None

        report = run_cycle(backend)

        reply.refresh_from_db()
        assert report.dispatched == 1
        assert Task.objects.get().phase == COORDINATING_PHASE
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert _notes(backend) == []

    def test_a_reply_that_names_it_goes_to_the_coordinator_and_binds_no_other_card(self) -> None:
        pending = open_card("700.1")
        withdrawn = _withdrawn("700.2")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["700.3"] = {"ts": "700.3", "thread_ts": "700.1"}
        backend.thread_replies["700.1"] = [{"ts": "700.1"}, {"ts": "700.2", "thread_ts": "700.1"}]
        reply = owner_event(backend, ts="700.3", root="700.1", text=f"#{withdrawn.pk} approve")
        assert reply is not None

        report = run_cycle(backend)

        pending.refresh_from_db()
        assert pending.is_pending
        assert report.dispatched == 1
        assert Task.objects.get().phase == COORDINATING_PHASE
        assert _notes(backend) == []

    def test_a_card_he_already_answered_keeps_its_answer_and_his_words_reach_the_coordinator(self) -> None:
        answered = open_card("900.1")
        answered.apply_answer("Approve", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["900.2"] = {"ts": "900.2", "thread_ts": "900.1"}
        backend.thread_replies["900.1"] = [{"ts": "900.1"}]
        reply = owner_event(backend, ts="900.2", root="900.1", text="Also keep the old branch")
        assert reply is not None

        report = run_cycle(backend)

        answered.refresh_from_db()
        reply.refresh_from_db()
        assert answered.answer_text == "Approve"
        assert not answered.is_pending
        assert _notes(backend) == []
        assert report.dispatched == 1
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert Task.objects.filter(phase=COORDINATING_PHASE).exists()
