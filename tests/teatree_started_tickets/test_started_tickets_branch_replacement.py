"""An owner's recorded yes to replace one pushed copy of a ticket's work branch is carried out once by the worker."""

from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from teatree.core import forge_push
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, Session, Ticket, Worktree
from teatree.core.models.owner_card_subject import issue_subject
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.core.models.owner_grant_use import OwnerGrantUse
from teatree.hooks.gate_escape import REPLACE_BRANCH_GATE
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.started_tickets import branch_replacement, publish, push_job
from teatree.utils.env import RUN_TASK_ENV
from tests._owner_channel import OWNER_SLACK_ID
from tests._stranded_fixtures import BRANCH, OpenMergeRequest, Slot, git, stranded

_REPLACE = "--force-with-lease"
_YES = "Replace the server copy"


def _answered(ticket: Ticket, server_copy: str) -> OwnerGrant:
    """The owner taps yes on a card that asks to replace *server_copy* of *ticket*'s branch."""
    card = QuestionCard(
        decision=AdminDecision.IRREVERSIBLE,
        checked=("The clean commit holds the same files as the server's copy.",),
        blocker="A push only adds to the server's copy.",
        why="The merge request cannot pass with the server's copy.",
        options=(CardOption(_YES, "The old commits leave the server.", recommended=True), CardOption("Leave it", "-")),
        about=issue_subject(branch_replacement.subject(ticket, server_copy), "The widget rollout plan"),
        allows_gate=REPLACE_BRANCH_GATE,
    )
    question = DeferredQuestion.record(
        "May the factory replace the server's copy of its work branch?",
        card=card,
        composed=True,
        task_session=Session.objects.create(ticket=ticket),
    )
    DeferredQuestion.objects.filter(pk=question.pk).update(slack_channel="D0OWNER", slack_ts="1795735000.000100")
    question.refresh_from_db()
    backend = MagicMock()
    backend.user_id = OWNER_SLACK_ID
    via = DeferredQuestion.ResolvedVia.SLACK
    bound = BoundAnswer(question=question, answer=_YES, answered_by=OWNER_SLACK_ID, via=via, typed_in=TypedIn.CHAT)
    assert apply_bound_answer(bound, backend=backend)
    return OwnerGrant.objects.get(subject=branch_replacement.subject(ticket, server_copy))


def _any_yes_on_the_ticket(ticket: Ticket) -> OwnerGrant:
    """The wildcard grant every other answered card about *ticket* records."""
    return OwnerGrant.objects.record(
        quote=_YES,
        source="slack:C0TEST:1795735000.000100",
        recorded_by="slack-listener:U0OWNER",
        scope=GrantScope(subject=ticket.issue_url),
        witness=GrantWitness(quote_found=True),
    )


def _uses() -> list[OwnerGrantUse]:
    return list(OwnerGrantUse.objects.filter(gate=REPLACE_BRANCH_GATE))


class TestReplacingATicketsPushedBranch(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(publish, "READ_BACK_PAUSE_SECONDS", 0.0)
        monkeypatch.delenv(RUN_TASK_ENV, raising=False)

    def setUp(self) -> None:
        self.ticket = stranded(self.slot, 1004, Ticket.State.TESTED)
        self.slot.diverge_origin(self.root)
        self.server_copy = self.slot.origin_head

    def _publish(self, *flags: str) -> str:
        printed = StringIO()
        with OpenMergeRequest(self.slot.local_head).served():
            call_command("started_tickets", "publish", str(self.ticket.pk), *flags, stdout=printed)
        return printed.getvalue()

    def _refused(self, *flags: str) -> str:
        local_before = self.slot.local_head
        with pytest.raises(CommandError) as refused:
            self._publish(*flags)
        assert self.slot.local_head == local_before
        return str(refused.value)

    def test_with_the_owners_yes_the_server_holds_the_local_tip_and_the_use_names_what_was_replaced(self) -> None:
        grant = _answered(self.ticket, self.server_copy)
        local = self.slot.local_head

        printed = self._publish(_REPLACE)

        assert self.slot.origin_head == local
        assert f"pushed {BRANCH} {local}" in printed
        [use] = _uses()
        assert (use.grant_id, self.server_copy in use.actor, BRANCH in use.actor) == (grant.pk, True, True)
        assert (grant.gates, self.server_copy[:12] in grant.subject) == ([REPLACE_BRANCH_GATE], True)
        kept = git("rev-parse", branch_replacement.kept_ref(BRANCH, self.server_copy), cwd=self.slot.path)
        assert kept == self.server_copy

    def test_a_local_tip_the_server_copy_already_contains_still_replaces_it(self) -> None:
        git("fetch", "-q", "origin", BRANCH, cwd=self.slot.path)
        git("merge", "-q", "--no-edit", "FETCH_HEAD", cwd=self.slot.path)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        merged = self.slot.origin_head
        git("reset", "-q", "--hard", "HEAD^1", cwd=self.slot.path)
        clean = self.slot.local_head
        _answered(self.ticket, merged)
        assert self._publish() == "nothing to push\n"

        self._publish(_REPLACE)

        assert self.slot.origin_head == clean

    def test_a_server_copy_the_local_tip_only_adds_to_is_pushed_without_any_yes(self) -> None:
        git("fetch", "-q", "origin", BRANCH, cwd=self.slot.path)
        git("reset", "-q", "--hard", "FETCH_HEAD", cwd=self.slot.path)
        self.slot.commit("more.txt")
        local = self.slot.local_head

        printed = self._publish(_REPLACE)

        assert (self.slot.origin_head, f"pushed {BRANCH} {local}" in printed) == (local, True)
        assert _uses() == []
        assert not git("for-each-ref", "refs/replaced/", cwd=self.slot.path)

    def test_without_a_recorded_yes_the_same_request_is_refused_and_the_server_copy_stays(self) -> None:
        refusal = self._refused(_REPLACE)

        assert "no recorded answer of the owner" in refusal
        assert self.slot.origin_head == self.server_copy
        assert _uses() == []

    def test_a_yes_for_another_commit_another_ticket_or_no_named_gate_does_not_allow_it(self) -> None:
        other = Ticket.objects.create(overlay=self.ticket.overlay, issue_url=f"{self.ticket.issue_url}1")
        _any_yes_on_the_ticket(self.ticket)
        _answered(self.ticket, "a" * 40)
        _answered(other, self.server_copy)

        refusal = self._refused(_REPLACE)

        assert branch_replacement.subject(self.ticket, self.server_copy) in refusal
        assert self.slot.origin_head == self.server_copy
        assert _uses() == []

    def test_a_server_copy_that_moved_after_it_was_read_is_refused_and_not_overwritten(self) -> None:
        _answered(self.ticket, self.server_copy)
        real_push = push_job.push_branch
        (self.root / "later").mkdir()

        def moved_meanwhile(**kwargs: object) -> forge_push.PushOutcome:
            self.slot.diverge_origin(self.root / "later", name="later.txt")
            return real_push(**kwargs)

        self.monkeypatch.setattr(push_job, "push_branch", moved_meanwhile)

        self._refused(_REPLACE)

        assert "later.txt" in git("ls-tree", "--name-only", BRANCH, cwd=self.slot.origin)
        assert _uses() == []

    def test_a_branch_that_is_not_the_factorys_own_work_branch_is_refused_even_with_a_yes(self) -> None:
        git("checkout", "-q", "main", cwd=self.slot.path)
        git("commit", "-q", "--allow-empty", "--amend", "-m", "rewritten base", cwd=self.slot.path)
        Worktree.objects.filter(ticket=self.ticket).update(branch="main")
        main_before = git("rev-parse", "main", cwd=self.slot.origin)
        _answered(self.ticket, main_before)

        refusal = self._refused(_REPLACE)

        named = branch_replacement.refusal(self.ticket, path=str(self.slot.path), branch="main", replaces=main_before)
        assert "factory/" in refusal
        assert "only a factory work branch is replaced" in named
        assert git("rev-parse", "main", cwd=self.slot.origin) == main_before

    def test_one_yes_replaces_once(self) -> None:
        _answered(self.ticket, self.server_copy)
        self._publish(_REPLACE)
        (self.root / "again").mkdir()
        self.slot.diverge_origin(self.root / "again", name="again.txt")
        self.slot.commit("more.txt")
        moved = self.slot.origin_head

        self._refused(_REPLACE)

        assert self.slot.origin_head == moved
        assert len(_uses()) == 1

    def test_with_a_replacement_approved_a_plain_push_does_not_merge_the_server_copy_back(self) -> None:
        _answered(self.ticket, self.server_copy)

        refusal = self._refused()

        assert "t3 push --force-with-lease" in refusal
        assert self.slot.origin_head == self.server_copy
