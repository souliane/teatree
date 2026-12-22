"""Owner choices that require further work reach a coordinator with the card and the chosen answer."""

from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.db import transaction
from django.test import TestCase, TransactionTestCase

from teatree.agents._runner_options import _build_options
from teatree.agents.claude_coordinator_limits import limits_of
from teatree.agents.coordinator_capabilities import AGENT_RUN, COORDINATOR_RUN, DISCARD, ask_about_danger
from teatree.box_probe.critical_workflows import _ask_the_admins
from teatree.core.answering.appliers import apply_answered
from teatree.core.answering.card_order import coordinator_carrier, settle_as_order
from teatree.core.answering.coordinator_actions import WORK_REQUEST_MARKER, _request_work
from teatree.core.modelkit.answer_text import ORDER_KEY
from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import MAX_EXHIBIT_CHARS
from teatree.core.models import ConfigSetting, DeferredQuestion, Task
from teatree.core.worktree.unshipped_work import escalate_unshipped_work_once
from teatree.loop.owner_card_answer import answer_cards_as_owner
from teatree.loop.scanners import inert_gate_questions
from teatree.merge_gates.merge_request_review_head import _Checkout, _hold_red, _hold_unlanded
from teatree.ops.models.intake_refusal_notice import IntakeRefusalNotice, RefusalKind
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.intake_refusal_notice import RefusalNoticeDelivery
from teatree.utils.pr_ref import PrRef
from tests._git_repo import make_git_repo, run_git
from tests._owner_channel import ADMIN_CHANNEL, owner_card, register_slack_person
from tests.factories import TaskFactory
from tests.teatree_core.intake.test_start_card_answered_in_words import _resident_coordinator
from tests.teatree_loop.scanners.test_inert_gate_questions import _UNDECIDED_SETTING, _undecided
from tests.teatree_owner_asks.test_owner_expedite import RecordingBackend


def _questions() -> Iterator[DeferredQuestion]:
    task = TaskFactory(ticket__short_description="Keep completed exports", ticket__overlay=FACTORY_OVERLAY)
    for run in (COORDINATOR_RUN, AGENT_RUN):
        ask_about_danger(task.pk, "discard", DISCARD, run=run)
        yield DeferredQuestion.objects.get(dedupe_marker=f"irreversible:{run}:{task.pk}:discard")
    _ask_the_admins("spring", "The release check stopped.")
    yield DeferredQuestion.objects.latest("pk")
    with patch("teatree.core.answering.coordinator_actions._permalink", return_value=""):
        _request_work(task, "Include the export date.")
    yield DeferredQuestion.objects.latest("pk")
    escalate_unshipped_work_once(task.ticket, paths=["checkout"])
    yield DeferredQuestion.objects.latest("pk")
    ConfigSetting.objects.set_value(_UNDECIDED_SETTING, value=False)
    inert_gate_questions.InertGateQuestionScanner(registry=_undecided(_UNDECIDED_SETTING)).scan()
    yield DeferredQuestion.objects.get(dedupe_marker__startswith=inert_gate_questions.MARKER_PREFIX)
    head = "a" * 40
    checkout = _Checkout("checkout", "work", "b" * 40, ("report",), (), 0)
    _hold_unlanded(task, head, [checkout])
    yield DeferredQuestion.objects.latest("pk")
    with patch("teatree.merge_gates.merge_request_review_head._fix_attempt_spent", return_value=True):
        _hold_red(task, PrRef(slug="example/widgets", pr_id=1, host_kind="gitlab"), head)
    yield DeferredQuestion.objects.latest("pk")
    for kind in RefusalKind:
        notice = IntakeRefusalNotice.objects.note("https://gitlab.com/example/widgets/-/issues/7", kind, "assignee")
        about = CardSubject.issue(notice.issue_url, "Keep completed exports")
        question, card = RefusalNoticeDelivery._card(notice, about)
        notice.record_card(question, card)
        notice.refresh_from_db()
        assert notice.question is not None
        yield notice.question


def _admins_resident() -> Task:
    resident = _resident_coordinator(FACTORY_OVERLAY)
    resident.slack_origin = {"asker_level": "admin"}
    resident.save(update_fields=["slack_origin"])
    return resident


class TestCardAnswerWork(TestCase):
    def test_only_the_approved_held_call_can_run_once(self) -> None:
        resident = _admins_resident()
        root = Path(self.enterContext(TemporaryDirectory()))
        checkout = make_git_repo(root / "work")
        other = make_git_repo(root / "other")
        for repo in (checkout, other):
            run_git(repo, "branch", "draft")
            run_git(repo, "branch", "other-draft")
        limits = limits_of(_build_options(resident, "ctx", phase=resident.phase, skills=[]).hooks)
        assert limits is not None
        screen = async_to_sync(limits.screen)
        name, exact = "Bash", {"command": "git branch -D draft\ngit status"}
        assert screen(name, exact, str(checkout)) is not None
        approved = DeferredQuestion.owner_pending().get()
        assert exact["command"] in approved.evidence["exhibit"]
        assert str(checkout) in approved.evidence["exhibit"]
        assert screen(name, exact, str(other)) is not None
        declined = DeferredQuestion.owner_pending().exclude(pk=approved.pk).get()
        assert answer_cards_as_owner([approved.pk], "Run it once", answered_by="operator:admin").answered
        assert answer_cards_as_owner([declined.pk], "Keep it held", answered_by="operator:admin").answered
        assert screen(name, exact, str(other)) is not None
        assert not DeferredQuestion.owner_pending().exists()
        approved.refresh_from_db()
        task = Task.objects.get(pk=approved.evidence[ORDER_KEY])
        assert task.parent_task_id == resident.pk
        retry_limits = limits_of(_build_options(task, "ctx", phase=task.phase, skills=[]).hooks)
        assert retry_limits is not None
        retry = async_to_sync(retry_limits.screen)
        assert retry(name, exact, str(other)) is not None
        assert retry(name, {"command": "git branch -D other-draft"}, str(checkout)) is not None
        assert retry(name, exact, str(checkout)) is None
        run_git(checkout, "branch", "-D", "draft")
        assert run_git(checkout, "branch", "--list", "draft") == ""
        assert run_git(other, "branch", "--list", "draft") == "draft"
        assert retry(name, exact, str(checkout)) is not None

    def test_a_held_call_too_long_to_show_whole_is_stopped_without_a_card(self) -> None:
        resident = _admins_resident()
        checkout = make_git_repo(Path(self.enterContext(TemporaryDirectory())) / "work")
        limits = limits_of(_build_options(resident, "ctx", phase=resident.phase, skills=[]).hooks)
        assert limits is not None
        command = "git branch -D draft\necho " + " ".join(["export-row"] * (MAX_EXHIBIT_CHARS // 10))

        held = async_to_sync(limits.screen)("Bash", {"command": command}, str(checkout))

        assert held is not None
        assert "do not retry it or ask about it" in held[0]
        assert not DeferredQuestion.owner_pending().exists()

    def test_a_second_hand_over_during_the_first_is_told_it_is_in_flight_and_starts_no_task(self) -> None:
        resident = _resident_coordinator(FACTORY_OVERLAY)
        card = next(_questions())
        answered = card.apply_answer("Keep the current work", resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
        assert answered is not None
        carry = coordinator_carrier(
            overlay=FACTORY_OVERLAY, ticket_id=None, key="card-answer", summary="Settle the card", brief="Keep it."
        )
        nested: list[int | None] = []

        def carry_while_handed_again(row: DeferredQuestion) -> Task | None:
            nested.append(settle_as_order(row, carry))
            return carry(row)

        handed = settle_as_order(answered, carry_while_handed_again)

        assert nested == [None]
        assert list(resident.child_tasks.values_list("pk", flat=True)) == [handed]

    def test_a_posted_card_delivers_in_its_recorded_overlay(self) -> None:
        register_slack_person("U0ADMIN", superuser=True)
        card = DeferredQuestion.record(
            "Should the factory include the export date?",
            card=owner_card(AdminDecision.PRODUCT_SCOPE),
            private_context={"overlay": "other-instance"},
            dedupe_marker=f"{WORK_REQUEST_MARKER}export-date",
        )
        card.mark_mirrored(channel=ADMIN_CHANNEL, slack_ts="1700000000.000001")
        assert card.apply_answer("Include it", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        card.audits.create(action="answered", resolver_id="slack:U0ADMIN")
        with patch(
            "teatree.ticket_intake.intake_refine_dispatch.messaging_from_overlay", return_value=RecordingBackend()
        ) as messaging:
            assert apply_answered(question_ids=[card.pk]) == 1
        card.refresh_from_db()
        assert Task.objects.get(pk=card.evidence[ORDER_KEY]).ticket.overlay == "other-instance"
        messaging.assert_called_once_with("other-instance")

    def test_every_offered_choice_and_written_decision_reaches_the_coordinator_once(self) -> None:
        resident = _resident_coordinator(FACTORY_OVERLAY)
        for card in _questions():
            options = CardOption.parse_all(card.options_json)
            for label in [option.label for option in options] or ["Keep the current work"]:
                with self.subTest(marker=card.dedupe_marker, label=label), transaction.atomic():
                    assert card.apply_answer(label, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
                    assert apply_answered(question_ids=[card.pk]) == 1
                    assert apply_answered(question_ids=[card.pk]) == 0
                    card.refresh_from_db()
                    work = Task.objects.get(pk=card.evidence[ORDER_KEY])
                    assert work.parent_task_id == resident.pk
                    assert card.question in work.execution_reason
                    assert label in work.execution_reason
                    transaction.set_rollback(True)


class TestInterruptedCardDelivery(TransactionTestCase):
    def test_interrupted_handoff_recovers_the_same_verified_task(self) -> None:
        resident = _resident_coordinator(FACTORY_OVERLAY)
        card = next(_questions())
        answered = card.apply_answer("Keep the current work", resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
        assert answered is not None
        carry = coordinator_carrier(
            overlay=FACTORY_OVERLAY,
            ticket_id=None,
            key="card-answer",
            summary="Settle the card",
            brief="Keep the work.",
        )

        def exit_before_dispatch(_row: DeferredQuestion) -> Task | None:
            raise SystemExit

        with pytest.raises(SystemExit):
            settle_as_order(answered, exit_before_dispatch)
        answered.refresh_from_db()
        assert answered.applied_at is None
        assert not resident.child_tasks.exists()

        def interrupted(row: DeferredQuestion) -> Task | None:
            assert carry(row) is not None
            raise SystemExit

        with pytest.raises(SystemExit):
            settle_as_order(answered, interrupted)
        [task] = resident.child_tasks.all()
        answered.refresh_from_db()
        assert answered.applied_at is None
        assert settle_as_order(answered, carry) == task.pk
        answered.refresh_from_db()
        assert answered.applied_at is not None
        assert answered.evidence[ORDER_KEY] == task.pk
        assert list(resident.child_tasks.all()) == [task]
