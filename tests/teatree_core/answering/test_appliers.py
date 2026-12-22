"""An answered card reaches the code that acts on it exactly once, whichever path recorded the answer."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase

from teatree.core.answering.appliers import (
    APPLY_FAILED_AUDIT_ACTION,
    NO_READER_AUDIT_ACTION,
    AnswerReader,
    ReadElsewhere,
    apply_answered,
    waits_for_an_admin,
)
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from tests._overlay_hooks import stub_overlay
from tests.factories import TaskFactory

_PREFIX = "gate-start:"


@contextmanager
def _registered(appliers: dict[str, AnswerReader]) -> Iterator[None]:
    overlay = stub_overlay(answer_appliers=lambda: appliers)
    with patch("teatree.core.overlay_loader.get_all_overlays", return_value={"gate": overlay}):
        yield


def _card(marker: str = f"{_PREFIX}1") -> DeferredQuestion:
    return DeferredQuestion.record("Start working on issue 1?", dedupe_marker=marker)


class _Recorder:
    def __init__(self, *, failures: int = 0, acts: bool = True) -> None:
        self.calls: list[int] = []
        self.failures = failures
        self.acts = acts

    def __call__(self, row: DeferredQuestion) -> bool:
        if self.failures:
            self.failures -= 1
            msg = "the issue tracker did not answer"
            raise RuntimeError(msg)
        self.calls.append(row.pk)
        return self.acts


class TestAnAnsweredCardIsAppliedByItsApplier(TestCase):
    def test_an_answer_recorded_without_any_sweep_is_applied_and_stamped(self) -> None:
        card = _card()
        card.apply_answer("skip", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        applier = _Recorder()

        with _registered({_PREFIX: applier}):
            assert apply_answered() == 1

        card.refresh_from_db()
        assert applier.calls == [card.pk]
        assert card.applied_at is not None

    def test_a_card_with_no_parked_task_is_covered(self) -> None:
        card = _card()
        assert card.parked_task_id is None
        card.apply_answer("start", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        with _registered({_PREFIX: _Recorder()}):
            apply_answered()

        card.refresh_from_db()
        assert card.applied_at is not None

    def test_an_applier_that_did_nothing_leaves_the_row_for_the_next_pass(self) -> None:
        card = _card()
        card.apply_answer("start", resolved_via=DeferredQuestion.ResolvedVia.POLICY)

        with _registered({_PREFIX: _Recorder(acts=False)}):
            assert apply_answered() == 0

        card.refresh_from_db()
        assert card.applied_at is None

    def test_a_row_with_no_registered_prefix_is_left_alone(self) -> None:
        card = _card("other:1")
        card.apply_answer("start", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        applier = _Recorder()

        with _registered({_PREFIX: applier}):
            assert apply_answered() == 0

        card.refresh_from_db()
        assert applier.calls == []
        assert card.applied_at is None

    def test_a_pending_card_is_not_applied(self) -> None:
        _card()
        applier = _Recorder()

        with _registered({_PREFIX: applier}):
            assert apply_answered() == 0

        assert applier.calls == []


class TestAFailingApplierIsReplayedOnce(TestCase):
    def test_a_raise_leaves_the_row_unapplied_with_an_audit_note(self) -> None:
        card = _card()
        card.apply_answer("skip", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        with _registered({_PREFIX: _Recorder(failures=1)}):
            assert apply_answered() == 0

        card.refresh_from_db()
        assert card.applied_at is None
        note = DeferredQuestionAudit.objects.get(question=card, action=APPLY_FAILED_AUDIT_ACTION).note
        assert "RuntimeError" in note

    def test_the_next_pass_applies_the_row_exactly_once(self) -> None:
        card = _card()
        card.apply_answer("skip", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        applier = _Recorder(failures=1)

        with _registered({_PREFIX: applier}):
            apply_answered()
            assert apply_answered() == 1
            assert apply_answered() == 0

        card.refresh_from_db()
        assert applier.calls == [card.pk]
        assert card.applied_at is not None

    def test_the_same_failure_is_noted_once(self) -> None:
        card = _card()
        card.apply_answer("skip", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        with _registered({_PREFIX: _Recorder(failures=2)}):
            apply_answered()
            apply_answered()

        assert DeferredQuestionAudit.objects.filter(question=card, action=APPLY_FAILED_AUDIT_ACTION).count() == 1

    def test_an_unreadable_registry_applies_nothing_and_raises_nothing(self) -> None:
        card = _card()
        card.apply_answer("skip", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        def broken() -> dict[str, Callable[[DeferredQuestion], bool]]:
            msg = "the overlay is not ready"
            raise RuntimeError(msg)

        overlay = stub_overlay(answer_appliers=broken)
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value={"gate": overlay}):
            assert apply_answered() == 0


class TestABoundAnswerIsAppliedAtOnce(TestCase):
    def test_the_answer_seam_applies_the_row_without_waiting_for_a_sweep(self) -> None:
        card = _card()
        applier = _Recorder()

        with _registered({_PREFIX: applier}):
            assert apply_bound_answer(
                BoundAnswer(question=card, answer="skip", answered_by="U1", typed_in=TypedIn.CHAT)
            )

        card.refresh_from_db()
        assert applier.calls == [card.pk]
        assert card.applied_at is not None

    def test_a_failing_applier_never_undoes_the_answer(self) -> None:
        card = _card()

        with _registered({_PREFIX: _Recorder(failures=1)}):
            assert apply_bound_answer(
                BoundAnswer(question=card, answer="skip", answered_by="U1", typed_in=TypedIn.CHAT)
            )

        card.refresh_from_db()
        assert card.answer_text == "skip"
        assert card.applied_at is None
        assert DeferredQuestionAudit.objects.filter(question=card, action=APPLY_FAILED_AUDIT_ACTION).exists()


def _owner_card(marker: str, **fields: object) -> DeferredQuestion:
    return DeferredQuestion.objects.create(question="Start working on issue 1?", dedupe_marker=marker, **fields)


class TestAnAnswerNoCodeTakesIsReportedWhenItIsGiven(TestCase):
    @staticmethod
    def _answered(
        card: DeferredQuestion, entries: dict[str, AnswerReader], *, via: str = DeferredQuestion.ResolvedVia.SLACK
    ) -> DeferredQuestion:
        card.apply_answer("Yes", resolved_via=via)
        with _registered(entries):
            apply_answered(question_ids=[card.pk])
            apply_answered(question_ids=[card.pk])
        card.refresh_from_db()
        return card

    @staticmethod
    def _reported(card: DeferredQuestion) -> int:
        return DeferredQuestionAudit.objects.filter(question=card, action=NO_READER_AUDIT_ACTION).count()

    def test_an_admins_answer_to_a_card_no_registered_entry_takes_is_reported_once(self) -> None:
        with self.assertLogs("teatree.core.answering.appliers", "ERROR") as logged:
            card = self._answered(_owner_card("unread-kind:1"), {_PREFIX: _Recorder()})

        assert self._reported(card) == 1
        assert "unread-kind:1" in "".join(logged.output)

    def test_an_agents_answer_and_an_internal_question_are_not_reported(self) -> None:
        agents = self._answered(_owner_card("unread-kind:2"), {}, via=DeferredQuestion.ResolvedVia.AGENT)
        internal = self._answered(_card("unread-kind:3"), {})

        assert (self._reported(agents), self._reported(internal)) == (0, 0)

    def test_an_answer_its_reader_takes_when_the_work_runs_is_neither_reported_nor_drained(self) -> None:
        reader = _Recorder()
        entries: dict[str, AnswerReader] = {_PREFIX: _Recorder(), "held-kind:": ReadElsewhere(reader)}

        card = self._answered(_owner_card("held-kind:1"), entries)

        with _registered(entries):
            assert not waits_for_an_admin(card)
        assert (card.applied_at, reader.calls, self._reported(card)) == (None, [], 0)

    def test_an_answer_a_parked_task_waits_on_is_not_reported(self) -> None:
        card = self._answered(_owner_card("asked-by-a-task:1", parked_task=TaskFactory()), {_PREFIX: _Recorder()})

        assert self._reported(card) == 0

    def test_a_report_that_cannot_be_written_never_stops_the_answer_being_applied(self) -> None:
        card = _owner_card("unread-kind:4")
        card.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        unwritable = patch.object(DeferredQuestionAudit.objects, "create", side_effect=DatabaseError("read-only"))

        with _registered({}), unwritable, self.assertLogs("teatree.core.answering.appliers", "ERROR") as logged:
            assert apply_answered(question_ids=[card.pk]) == 0

        assert "could not be checked for a reader" in "".join(logged.output)
