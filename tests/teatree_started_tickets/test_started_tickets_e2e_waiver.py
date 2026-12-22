"""An admin's waiver on a waiver card records the e2e bypass at the commit the card names, and nothing else."""

import contextlib
import io
import json
import os
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase

from teatree.agents.live_delivery import TICKET_ID_ENV
from teatree.core.answering.appliers import AnswerApplier, apply_answered
from teatree.core.gates.dod_gate import override_reason, record_override
from teatree.core.gates.e2e_mandatory_gate import GateInputs
from teatree.core.gates.e2e_waiver import (
    ask_owner_for_e2e_waiver,
    e2e_waiver_scope,
    record_e2e_waiver,
    take_owner_e2e_waiver,
)
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import Session, Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.e2e_bypass import E2EBypassApproval, E2EBypassApprovalError
from teatree.core.models.e2e_checkout_inputs import E2eCheckoutInputs
from teatree.core.models.gate_escape import GateEscape
from teatree.core.models.ticket_e2e_heads import e2e_bypass_recorded
from teatree.core.question_heal import live_owner_questions
from teatree.loop.question_drain import SweepContext
from teatree.started_tickets.e2e_waiver import WAIVE_ONCE, waiver_marker
from tests._git_repo import make_git_repo, run_git
from tests.db_alias import run_racing_threads

pytestmark = pytest.mark.usefixtures("e2e_scene")

MR = "https://gitlab.com/example-group/example-client/-/merge_requests/9001"
ADMIN = "operator:00000001-0000-4000-8000-000000000001"
RUN = "Require a local browser run"
ROUTES = Path(__file__).resolve().parents[2] / "src/teatree/agent_sandbox/t3_routes.toml"
_MEET_SECONDS = 3.0


def _push(repo: Path) -> None:
    run_git(repo, "commit", "-q", "--allow-empty", "-m", "next")


class _WaiverCards(TransactionTestCase):
    def setUp(self) -> None:
        self.repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "web")
        self.head = run_git(self.repo, "rev-parse", "HEAD")
        self.ticket = self._ticket(1217, self.repo)

    def _ticket(self, number: int, repo: Path) -> Ticket:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://example.com/issues/{number}")
        Worktree.objects.create(
            ticket=ticket,
            repo_path="example-group/example-client",
            branch=f"{number}-x",
            extra={"worktree_path": str(repo)},
        )
        return ticket

    def _card(
        self, *, marker_ticket: Ticket | None = None, head: str = "", subject_head: str = "", waive: str = WAIVE_ONCE
    ) -> DeferredQuestion:
        head = head or self.head
        card = QuestionCard(
            decision=AdminDecision.IRREVERSIBLE,
            checked=("Nothing in this change shows in the app.",),
            blocker="No browser run can reach the branch from here.",
            why="The merge request waits for a browser run until an admin waives it.",
            options=(
                CardOption(waive, "The check is waived for this commit only and recorded.", recommended=True),
                CardOption(RUN, "Shipping waits until a lane with Docker runs the page on this branch."),
            ),
            about=CardSubject.merge_request(MR, "Close the export test gaps", head=subject_head or head),
        )
        return DeferredQuestion.record(
            "Approve skipping the browser check once for this commit?",
            dedupe_marker=waiver_marker(marker_ticket or self.ticket, head),
            card=card,
            task_session=Session.objects.create(ticket=self.ticket, agent_id="e2e"),
        )

    def _answer(self, card: DeferredQuestion, answer: str = WAIVE_ONCE, *, admin: str = ADMIN) -> int:
        self._answered(card, answer, admin=admin)
        return apply_answered(question_ids=[card.pk])

    def _answered(self, card: DeferredQuestion, answer: str = WAIVE_ONCE, *, admin: str = ADMIN) -> None:
        answered = card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
        DeferredQuestionAudit.objects.create(
            question=answered, action="answered", answer_text=answer, resolver_id=admin
        )

    def _waived(self) -> bool:
        self.ticket.refresh_from_db()
        return bool(override_reason(self.ticket)) or e2e_bypass_recorded(self.ticket)

    def _approvals(self) -> int:
        return E2EBypassApproval.objects.filter(ticket=self.ticket).count()


class TestAWaiverCardWhoseOverlayCannotBeLoaded(_WaiverCards, TestCase):
    def _healed_beside_a_card_of_a_gone_overlay(self) -> tuple[DeferredQuestion, DeferredQuestion]:
        healed = self._card()
        assert record_e2e_waiver(self.ticket, self.head, approver=ADMIN, reason="Skip the browser check once.")
        orphan = self._ticket(1218, self.repo)
        Ticket.objects.filter(pk=orphan.pk).update(overlay="gone-overlay")
        self.ticket = Ticket.objects.get(pk=orphan.pk)
        return healed, self._card()

    def test_the_owner_queue_still_drains_the_others_and_keeps_it_open(self) -> None:
        healed, stuck = self._healed_beside_a_card_of_a_gone_overlay()

        live = live_owner_questions()

        assert healed not in live
        assert stuck in live

    def test_the_tick_sweep_still_proves_the_others_healed_and_not_it(self) -> None:
        healed, stuck = self._healed_beside_a_card_of_a_gone_overlay()

        context = SweepContext.build(list(DeferredQuestion.owner_pending()))

        assert healed.pk in context.healed["waiver_obsolete"]
        assert stuck.pk not in context.healed["waiver_obsolete"]


class TestTwoPassesOnOneWaiverCard(_WaiverCards):
    def test_two_passes_at_once_record_one_approval(self) -> None:
        card = self._card()
        self._answered(card)
        meet = threading.Barrier(2, timeout=_MEET_SECONDS)
        peek = E2EBypassApproval.has_unconsumed

        def peek_together(ticket: Ticket, head_sha: str) -> bool:
            with contextlib.suppress(threading.BrokenBarrierError):
                meet.wait()
            return peek(ticket, head_sha)

        with patch.object(E2EBypassApproval, "has_unconsumed", side_effect=peek_together):
            run_racing_threads(lambda _index: apply_answered(question_ids=[card.pk]), 2)

        assert self._approvals() == 1


class TestAWaiverCard(_WaiverCards, TestCase):
    def test_a_pass_that_dies_before_its_stamp_leaves_no_second_usable_approval(self) -> None:
        card = self._card()
        self._answered(card)

        def die_before_the_stamp(applier: AnswerApplier, row: DeferredQuestion, _unapplied: object) -> bool:
            applier(row)
            raise SystemExit

        with (
            patch("teatree.core.answering.appliers._apply_and_stamp", side_effect=die_before_the_stamp),
            pytest.raises(SystemExit),
        ):
            apply_answered(question_ids=[card.pk])
        E2EBypassApproval.consume(self.ticket, self.head)

        assert apply_answered(question_ids=[card.pk]) == 1
        assert self._approvals() == 1

    def test_a_waiver_request_retires_when_its_checkout_moves(self) -> None:
        card = ask_owner_for_e2e_waiver(self.ticket, self.head)
        assert card is not None
        assert card in live_owner_questions()

        _push(self.repo)

        assert card not in live_owner_questions()
        assert not self._waived()

    def test_an_existing_waiver_retires_a_second_request_for_the_same_head(self) -> None:
        card = self._card()
        assert record_e2e_waiver(self.ticket, self.head, approver=ADMIN, reason="Skip the browser check once.")

        assert card not in live_owner_questions()
        assert E2EBypassApproval.has_unconsumed(self.ticket, self.head)

    def test_a_waiver_request_retires_once_the_browser_check_at_its_head_is_satisfied(self) -> None:
        card = self._card()
        satisfied = GateInputs(self.ticket, ["README.md"], self.head, display_impacting=False)

        with patch.object(Ticket, "e2e_gate_inputs", return_value=E2eCheckoutInputs((satisfied,))):
            assert card not in live_owner_questions()

    def test_a_satisfied_check_at_another_head_keeps_the_waiver_request(self) -> None:
        card = self._card()
        elsewhere = GateInputs(self.ticket, ["README.md"], "b" * 40, display_impacting=False)

        with patch.object(Ticket, "e2e_gate_inputs", return_value=E2eCheckoutInputs((elsewhere,))):
            assert card in live_owner_questions()

    def test_a_check_satisfied_on_another_checkout_keeps_the_waiver_for_this_head(self) -> None:
        card = self._card()
        unserved = GateInputs(self.ticket, ["libs/feature/src/lib/page.ts"], self.head, display_impacting=True)
        served_elsewhere = GateInputs(self.ticket, ["README.md"], "b" * 40, display_impacting=False)

        with patch.object(Ticket, "e2e_gate_inputs", return_value=E2eCheckoutInputs((unserved, served_elsewhere))):
            assert card in live_owner_questions()

    def test_an_unrelated_checkout_does_not_keep_an_obsolete_waiver_open(self) -> None:
        card = self._card()
        Worktree.objects.create(
            ticket=self.ticket, repo_path="example-group/example-backend", branch="work", extra={"worktree_path": ""}
        )
        _push(self.repo)
        assert card not in live_owner_questions()

    def test_an_unreadable_checkout_in_scope_keeps_the_waiver_pending(self) -> None:
        card = self._card()
        Worktree.objects.create(
            ticket=self.ticket,
            repo_path="example-group/example-client",
            branch="other-work",
            extra={"worktree_path": str(self.repo.parent / "missing")},
        )
        _push(self.repo)
        assert card in live_owner_questions()

    def test_an_invalid_commit_cannot_be_applied_or_retired_as_a_waiver(self) -> None:
        card = self._card(head="invalid")
        _push(self.repo)
        assert card in live_owner_questions()
        assert self._answer(card) == 1
        assert not self._waived()

    def test_an_answer_records_its_waiver_with_no_git_read_inside_a_transaction(self) -> None:
        card = self._card()
        self.enterContext(patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"))

        assert self._answer(card) == 1
        assert self._waived()

    def test_a_recorded_answer_replays_when_the_checkout_returns(self) -> None:
        card = self._card()
        offline = self.repo.with_name("offline")
        self.repo.rename(offline)

        assert self._answer(card) == 0
        card.refresh_from_db()
        assert card.applied_at is None
        assert not self._waived()

        offline.rename(self.repo)
        assert apply_answered(question_ids=[card.pk]) == 1
        assert self._waived()

    def test_a_recorded_answer_for_a_merged_ticket_settles_without_a_waiver(self) -> None:
        card = self._card()
        self.repo.rename(self.repo.with_name("removed"))
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.MERGED)

        assert self._answer(card) == 1
        assert not self._waived()

    def test_a_gate_approval_is_available_when_the_checkout_returns(self) -> None:
        scope = e2e_waiver_scope(self.ticket, self.head)
        grant = GateEscape.objects.grant_human(scope, issuer_id=ADMIN, ttl=timedelta(hours=1))
        offline = self.repo.with_name("offline")
        self.repo.rename(offline)

        assert not take_owner_e2e_waiver(self.ticket, self.head)
        grant.refresh_from_db()
        assert grant.recorded_at is None

        offline.rename(self.repo)
        assert take_owner_e2e_waiver(self.ticket, self.head)
        assert self._waived()
        grant.refresh_from_db()
        assert grant.recorded_at is not None

    def test_a_gate_approval_survives_a_recording_that_fails(self) -> None:
        grant = GateEscape.objects.grant_human(
            e2e_waiver_scope(self.ticket, self.head), issuer_id=ADMIN, ttl=timedelta(hours=1)
        )
        with (
            patch.object(E2EBypassApproval, "record", side_effect=E2EBypassApprovalError("refused")),
            pytest.raises(E2EBypassApprovalError),
        ):
            take_owner_e2e_waiver(self.ticket, self.head)
        grant.refresh_from_db()
        assert grant.recorded_at is None

        assert take_owner_e2e_waiver(self.ticket, self.head)
        grant.refresh_from_db()
        assert grant.recorded_at is not None
        assert E2EBypassApproval.has_unconsumed(self.ticket, self.head)

    def test_the_waiver_records_the_bypass_at_that_commit_only(self) -> None:
        assert self._answer(self._card()) == 1

        approval = E2EBypassApproval.objects.get(ticket=self.ticket)
        assert (approval.head_sha, approval.approver_id, approval.consumed_at) == (self.head, ADMIN, None)
        assert self._waived()
        _push(self.repo)
        assert not self._waived()

    def test_the_other_option_records_nothing(self) -> None:
        assert self._answer(self._card(), RUN) == 1

        assert not E2EBypassApproval.objects.exists()
        assert not self._waived()

    def test_a_recommended_option_with_another_label_records_nothing(self) -> None:
        assert self._answer(self._card(waive="Ship it"), "Ship it") == 1

        assert not E2EBypassApproval.objects.exists()
        assert not self._waived()

    def test_an_answer_naming_no_admin_records_nothing_and_replays(self) -> None:
        card = self._card()

        assert self._answer(card, admin="") == 0

        assert not E2EBypassApproval.objects.exists()
        card.refresh_from_db()
        assert card.applied_at is None

    def test_a_card_not_bound_to_its_own_ticket_and_subject_head_records_nothing(self) -> None:
        other = self._ticket(1218, self.repo)
        for card in (self._card(marker_ticket=other), self._card(subject_head="c" * 40)):
            with self.subTest(marker=card.dedupe_marker):
                assert self._answer(card) == 1

        assert not E2EBypassApproval.objects.exists()
        assert not self._waived()

    def test_a_commit_that_is_no_longer_the_head_records_nothing(self) -> None:
        stale = self._card()
        _push(self.repo)

        assert self._answer(stale) == 1

        assert not E2EBypassApproval.objects.exists()
        assert not self._waived()

    def test_the_sandbox_hint_names_the_marker_and_the_waive_label(self) -> None:
        routes = ROUTES.read_text(encoding="utf-8")

        assert "e2e-waiver:<ticket id>:<full head sha>" in routes
        assert WAIVE_ONCE in routes

    def test_a_card_raised_through_questions_record_is_bound_and_its_waiver_applied(self) -> None:
        Session.objects.create(ticket=self.ticket, agent_id="e2e")
        options = [
            {"label": WAIVE_ONCE, "description": "The check is waived for this commit only.", "recommended": True},
            {"label": RUN, "description": "Shipping waits for a browser run on this branch."},
        ]
        with patch.dict(os.environ, {TICKET_ID_ENV: str(self.ticket.pk)}):
            call_command(
                "questions",
                "record",
                "Approve skipping the browser check once for this commit?",
                "--decision",
                "irreversible",
                "--checked",
                "Nothing in this change shows in the app.",
                "--why",
                "The merge request waits for a browser run until an admin waives it.",
                "--dedupe-marker",
                waiver_marker(self.ticket, self.head),
                "--blocker",
                "No browser run can reach the branch from here.",
                "--subject-url",
                MR,
                "--subject-title",
                "Close the export test gaps",
                "--subject-head",
                self.head,
                "--options",
                json.dumps(options),
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )

        assert self._answer(DeferredQuestion.objects.get(dedupe_marker=waiver_marker(self.ticket, self.head))) == 1

        assert E2EBypassApproval.objects.get(ticket=self.ticket).head_sha == self.head

    def test_a_ticket_wide_override_stays_ticket_wide_after_a_waiver(self) -> None:
        record_override(self.ticket, "a person ruled this ticket needs no browser run", "slack:U-ADMIN")

        assert self._answer(self._card()) == 1

        assert E2EBypassApproval.objects.get(ticket=self.ticket).head_sha == self.head
        _push(self.repo)
        self.ticket.refresh_from_db()
        assert override_reason(self.ticket) == "a person ruled this ticket needs no browser run"
