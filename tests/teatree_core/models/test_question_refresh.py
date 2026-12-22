import json
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.utils import timezone

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import BotPing, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit, DeferredQuestionError
from teatree.core.notify_question_drains import _post, _question_ping_slot
from teatree.core.question_heal import ProducerCardRepair, refresh_checked_facts, withhold
from teatree.loop.owner_card_composer import Composed, Dropped, Failed, settle
from teatree.utils.thread_db import close_thread_db_connections

QUESTION = "Should I close the saved work?"
CARD = QuestionCard(
    decision=AdminDecision.IRREVERSIBLE,
    checked=("All work was read back from the forge.",),
    blocker="Only you may close the saved work.",
    why="Your answer decides whether this work continues.",
    about=CardSubject.factory("The saved work"),
    material=(("work", "unchanged"),),
    options=(
        CardOption("Keep it", "The work stays available.", recommended=True),
        CardOption("Close it", "The saved work is closed."),
    ),
)


@pytest.fixture
def malformed(db: None) -> DeferredQuestion:
    row = DeferredQuestion.record(
        QUESTION, card=CARD, dedupe_marker="repair:saved-work", private_context={"overlay": "test"}, composed=True
    )
    evidence = {
        **row.evidence,
        "checked": ["An old finding " + "x" * 210 + "…"],
        "exhibit": "API_TOKEN=secret-value-for-redaction",
        "composition_error": "old failure",
    }
    DeferredQuestion.objects.filter(pk=row.pk).update(evidence=evidence)
    row.refresh_from_db()
    return row


def record(**changes: object) -> DeferredQuestion:
    values = {
        "card": CARD,
        "dedupe_marker": "repair:saved-work",
        "private_context": {"overlay": "test"},
        "refresh_unmirrored": refresh_checked_facts,
        **changes,
    }
    return DeferredQuestion.record(QUESTION, **values)


def test_refresh_audits_redacted_evidence_and_keeps_context(malformed: DeferredQuestion) -> None:
    original = dict(malformed.evidence)
    repaired = record()
    assert repaired.pk == malformed.pk
    assert repaired.is_pending
    assert repaired.composed_at is None
    assert repaired.evidence["private_context"] == original["private_context"]
    audit = repaired.audits.get(action="facts_refreshed")
    assert "secret-value-for-redaction" not in audit.note
    evidence = json.loads(audit.note)
    assert evidence["before"]["checked"] == original["checked"]
    assert evidence["after"]["checked"] == list(CARD.checked)
    assert evidence["before"]["sha256"] != evidence["after"]["sha256"]
    assert record().pk == repaired.pk
    assert repaired.audits.count() == 1


@pytest.mark.parametrize(
    "change",
    ["decision", "options", "material", "private_context", "task", "session", "run", "why", "subject", "unknown_scope"],
)
def test_changed_business_or_identity_refuses(malformed: DeferredQuestion, change: str) -> None:
    changes = {
        "decision": {"card": replace(CARD, decision=AdminDecision.PRODUCT_SCOPE)},
        "options": {
            "card": replace(
                CARD, options=(replace(CARD.options[0], description="A different consequence."), CARD.options[1])
            )
        },
        "material": {"card": replace(CARD, material=(("work", "changed"),))},
        "private_context": {"private_context": {"overlay": "test", "secret": "different"}},
        "run": {"run_id": "different"},
        "session": {"session_id": "different-session"},
        "why": {"card": replace(CARD, why="Another decision needs your answer.")},
        "subject": {"card": replace(CARD, about=CardSubject.factory("Different saved work"))},
        "unknown_scope": {"private_context": {"overlay": ""}},
    }
    if change == "task":
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/1", overlay="test")
        changes[change] = {
            "parked_task": Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        }
    before = dict(malformed.evidence)
    with pytest.raises(DeferredQuestionError):
        record(**changes[change])
    malformed.refresh_from_db()
    assert malformed.evidence == before
    assert not malformed.audits.exists()


@pytest.mark.parametrize(
    "state",
    [
        "mirrored",
        "answered",
        "dismissed",
        "thread",
        "channel_only",
        "applied",
        "resolved",
        "delivery_claim",
        "unverified_delivery",
        "ambiguous",
    ],
)
def test_closed_or_unproven_delivery_refuses(malformed: DeferredQuestion, state: str) -> None:
    updates = {
        "mirrored": {"slack_ts": "10.1", "slack_channel": "C1"},
        "answered": {"answered_at": timezone.now(), "answer_text": "Keep it"},
        "dismissed": {"dismissed_at": timezone.now()},
        "thread": {"thread_ts": "10.1"},
        "channel_only": {"slack_channel": "C1"},
        "applied": {"applied_at": timezone.now()},
        "resolved": {"resolved_via": DeferredQuestion.ResolvedVia.LOCAL},
    }
    if state in updates:
        DeferredQuestion.objects.filter(pk=malformed.pk).update(**updates[state])
    elif state == "ambiguous":
        DeferredQuestion.objects.create(question=QUESTION, dedupe_marker=malformed.dedupe_marker)
    else:
        BotPing.objects.create(
            idempotency_key=f"mirror-deferred-question:{malformed.stable_notify_ref}",
            kind="question",
            status="sending" if state == "delivery_claim" else "sent_unverified",
            text="A card.",
        )
    malformed.refresh_from_db()
    proposed = DeferredQuestion(
        question=QUESTION,
        evidence={**CARD.to_evidence(), "private_context": {"overlay": "test"}},
        options_json=CARD.options_json(),
        options_hash=malformed.options_hash,
        dedupe_marker=malformed.dedupe_marker,
    )
    with pytest.raises(DeferredQuestionError):
        refresh_checked_facts(malformed, proposed)
    assert not malformed.audits.exists()


def test_active_delivery_excludes_refresh(malformed: DeferredQuestion) -> None:
    before = dict(malformed.evidence)
    with _question_ping_slot() as held:
        assert held
        with pytest.raises(DeferredQuestionError, match="sender is busy"):
            record()
    malformed.refresh_from_db()
    assert malformed.evidence == before
    assert not malformed.audits.exists()


def test_answer_winning_before_reread_is_preserved(malformed: DeferredQuestion) -> None:
    stale = DeferredQuestion.objects.get(pk=malformed.pk)
    assert DeferredQuestion.consume(malformed.pk, answer="Keep it") is not None
    with pytest.raises(DeferredQuestionError):
        record()
    stale.refresh_from_db()
    assert stale.answer_text == "Keep it"
    assert stale.answered_at is not None
    assert not stale.audits.exists()


def test_sender_captured_before_refresh_cannot_deliver_old_card(malformed: DeferredQuestion) -> None:
    stale = DeferredQuestion.objects.get(pk=malformed.pk)
    record()
    with patch("teatree.core.notify_question_drains.send_owner_question") as send:
        outcome = _post(stale, "mirror", backend=None, user_id="", now=timezone.now())
    assert not outcome.sent
    send.assert_not_called()


def test_old_composer_cannot_overwrite_repaired_facts(malformed: DeferredQuestion) -> None:
    DeferredQuestion.objects.filter(pk=malformed.pk).update(composed_at=None)
    stale = DeferredQuestion.objects.get(pk=malformed.pk)
    record()
    assert settle(stale, Composed(QUESTION, CARD.why)) == "failed"
    malformed.refresh_from_db()
    assert malformed.evidence["checked"] == list(CARD.checked)
    assert malformed.composed_at is None


def test_matching_but_unknown_scope_refuses(malformed: DeferredQuestion) -> None:
    DeferredQuestion.objects.filter(pk=malformed.pk).update(
        evidence={**malformed.evidence, "private_context": {"overlay": ""}}
    )
    with pytest.raises(DeferredQuestionError, match="scope is unknown"):
        record(private_context={"overlay": ""})
    assert not malformed.audits.exists()


@pytest.mark.django_db(transaction=True)
class TestConcurrentSender:
    def test_concurrent_sender_holds_the_shared_slot(self, malformed: DeferredQuestion) -> None:
        ready: Future[None] = Future()
        release = threading.Event()

        def sending() -> bool:
            try:
                with _question_ping_slot() as held:
                    assert held
                    ready.set_result(None)
                    release.wait()
                    return held
            except BaseException as error:
                if not ready.done():
                    ready.set_exception(error)
                raise
            finally:
                close_thread_db_connections()

        with ThreadPoolExecutor(max_workers=1) as pool:
            sender = pool.submit(sending)
            try:
                ready.result()
                before = dict(malformed.evidence)
                with pytest.raises(DeferredQuestionError, match="sender is busy"):
                    record()
                malformed.refresh_from_db()
                assert malformed.evidence == before
            finally:
                release.set()
            assert sender.result()
        assert not malformed.audits.exists()
        assert record().pk == malformed.pk
        assert malformed.audits.filter(action="facts_refreshed").count() == 1


def test_already_valid_composed_card_is_unchanged_on_producer_repetition(db: None) -> None:
    row = DeferredQuestion.record(
        QUESTION, card=CARD, dedupe_marker="repair:saved-work", private_context={"overlay": "test"}, composed=True
    )
    original_stamp = row.composed_at
    evidence = {**row.evidence, "why": "Your decision keeps the saved work available.", "composed_question": QUESTION}
    DeferredQuestion.objects.filter(pk=row.pk).update(evidence=evidence)
    assert record().pk == row.pk
    row.refresh_from_db()
    assert row.evidence == evidence
    assert row.composed_at == original_stamp
    assert original_stamp is not None
    assert not row.audits.exists()


def test_unknown_evidence_is_not_erased_as_composition_metadata(malformed: DeferredQuestion) -> None:
    before = {**malformed.evidence, "composition_business_scope": "another customer"}
    DeferredQuestion.objects.filter(pk=malformed.pk).update(evidence=before)
    with pytest.raises(DeferredQuestionError, match="decision or private context changed"):
        record()
    malformed.refresh_from_db()
    assert malformed.evidence == before
    assert not malformed.audits.exists()


@pytest.mark.parametrize(
    "outcome", [Dropped("The decision is no longer needed."), Failed("The old composition failed.")]
)
def test_all_stale_composer_outcomes_leave_repaired_facts_pending(
    malformed: DeferredQuestion, outcome: Dropped | Failed
) -> None:
    stale = DeferredQuestion.objects.get(pk=malformed.pk)
    record()
    assert settle(stale, outcome) == "failed"
    malformed.refresh_from_db()
    assert malformed.is_pending
    assert malformed.evidence["checked"] == list(CARD.checked)
    assert "composition_error" not in malformed.evidence


def test_stale_validation_cannot_withhold_the_repaired_owner_card(malformed: DeferredQuestion) -> None:
    stale = DeferredQuestion.objects.get(pk=malformed.pk)
    record()
    assert not withhold(stale, ["The old finding was too long."])
    malformed.refresh_from_db()
    assert malformed.audience == DeferredQuestion.Audience.ADMIN_QUESTION
    assert malformed.is_pending
    assert malformed.evidence["checked"] == list(CARD.checked)


def test_failed_audit_rolls_back_the_evidence_refresh(malformed: DeferredQuestion) -> None:
    before = dict(malformed.evidence)
    with (
        patch.object(DeferredQuestionAudit, "save", side_effect=DatabaseError("audit unavailable")),
        pytest.raises(DatabaseError),
    ):
        record()
    malformed.refresh_from_db()
    assert malformed.evidence == before
    assert malformed.composed_at is not None
    assert not malformed.audits.exists()


def test_fact_repair_cannot_mint_authorship_from_a_proposed_composed_flag(malformed: DeferredQuestion) -> None:
    DeferredQuestion.objects.filter(pk=malformed.pk).update(composed_at=None)
    malformed.refresh_from_db()

    repaired = record(composed=True)

    assert repaired.pk == malformed.pk
    assert repaired.composed_at is None
    assert "composed_question" not in repaired.evidence
    assert repaired.audits.filter(action="facts_refreshed").count() == 1


def test_non_mapping_private_context_cannot_be_repaired(malformed: DeferredQuestion) -> None:
    original = {**malformed.evidence, "private_context": ["unknown"]}
    DeferredQuestion.objects.filter(pk=malformed.pk).update(evidence=original)
    with pytest.raises(DeferredQuestionError, match="scope is unknown"):
        record()
    malformed.refresh_from_db()
    assert malformed.evidence == original
    assert not malformed.audits.exists()


def test_repeating_unchanged_checked_facts_does_not_recompose_or_audit(malformed: DeferredQuestion) -> None:
    proposed = DeferredQuestion.objects.get(pk=malformed.pk)
    proposed.evidence = {key: value for key, value in proposed.evidence.items() if key != "composition_error"}
    before, stamp = dict(malformed.evidence), malformed.composed_at
    assert not refresh_checked_facts(malformed, proposed)
    malformed.refresh_from_db()
    assert (malformed.evidence, malformed.composed_at) == (before, stamp)
    assert not malformed.audits.exists()


def test_a_stale_producer_cannot_replace_facts_another_producer_already_made_valid(malformed: DeferredQuestion) -> None:
    original = malformed
    evidence = {**original.evidence, "checked": list(CARD.checked), "exhibit": ""}
    DeferredQuestion.objects.filter(pk=original.pk).update(evidence=evidence)
    proposed = DeferredQuestion.objects.get(pk=original.pk)
    proposed.evidence = {**evidence, "checked": ["A later check found the saved work unchanged."]}
    with pytest.raises(DeferredQuestionError, match="stored owner card is already valid"):
        refresh_checked_facts(original, proposed)
    original.refresh_from_db()
    assert original.evidence == evidence
    assert not original.audits.exists()


def test_revised_facts_must_form_a_valid_card_before_they_replace_persisted_facts(malformed: DeferredQuestion) -> None:
    before = dict(malformed.evidence)
    proposed = DeferredQuestion.objects.get(pk=malformed.pk)
    proposed.evidence = {**before, "checked": ["Still cut…"], "exhibit": ""}
    with pytest.raises(DeferredQuestionError, match="revised facts do not form a valid owner card"):
        refresh_checked_facts(malformed, proposed)
    malformed.refresh_from_db()
    assert malformed.evidence == before
    assert not malformed.audits.exists()


def test_an_original_producer_can_withdraw_its_unchanged_unmirrored_pending_card(malformed: DeferredQuestion) -> None:
    before = dict(malformed.evidence)
    ProducerCardRepair(malformed).withdraw("The original trigger has healed.", resolver_id="test_original_producer")
    malformed.refresh_from_db()
    assert malformed.dismissed_at is not None
    assert malformed.resolved_via == DeferredQuestion.ResolvedVia.STALE
    assert malformed.evidence == before
    assert malformed.answer_text == ""
    assert malformed.audits.get(action="dismissed").resolver_id == "test_original_producer"


def test_withdrawal_refuses_a_card_that_changed_after_the_producer_read_it(malformed: DeferredQuestion) -> None:
    DeferredQuestion.objects.filter(pk=malformed.pk).update(question="Should I retain a different piece of work?")
    with pytest.raises(DeferredQuestionError, match="changed before withdrawal"):
        ProducerCardRepair(malformed).withdraw("The old trigger healed.", resolver_id="test_original_producer")
    malformed.refresh_from_db()
    assert malformed.is_pending
    assert malformed.question == "Should I retain a different piece of work?"
    assert not malformed.audits.exists()
