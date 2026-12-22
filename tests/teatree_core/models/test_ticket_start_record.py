"""No task on a ticket is created before an admin approved its start, whichever path starts it."""

import io
import time
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.intake.ticket_start_approval import sweep
from teatree.core.management.commands.do import _approve_when_interactive
from teatree.core.models import (
    DeferredQuestion,
    Directive,
    DirectiveDispatch,
    IncomingEvent,
    MergeClear,
    PullRequest,
    Session,
    Task,
    Ticket,
)
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.critic_dispatch import CriticDispatch
from teatree.core.models.errors import StartNotApprovedError
from teatree.core.models.mechanism_sketch import sketch_from_envelope
from teatree.core.models.owner_grant import GrantWitness, OwnerGrant
from teatree.core.models.provenance import Provenance
from teatree.core.models.ticket_review_admission import AUTOMATIC, ORIGIN_KEY, OWN
from teatree.core.models.ticket_start_record import (
    StartSource,
    approve_start,
    never_start,
    refuse_start_forever,
    start_approval,
    start_refusal,
)
from teatree.loop.dispatch import DispatchAction
from teatree.loop.dispatch_tables import AGENT_BY_KIND
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.slack_answer.orchestration import WorkOrigin, dispatch_work
from teatree.loops.directive_loop.implement import schedule_directive_implementation
from teatree.types import START_TICKET_CARD, AskerLevel
from teatree.utils.env import RUN_TASK_ENV
from tests._expedite_kit import expedite_rows
from tests._overlay_hooks import stub_overlay
from tests._own_merge_request_scope import owners_listing, owners_merge_requests_in_scope
from tests._owner_channel import answer_on_slack, register_slack_person, work_reading
from tests._start_gate import ROOT, Hop, at_a_terminal
from tests.teatree_core.models.test_mechanism_sketch import valid_envelope

pytestmark = pytest.mark.real_start_gate

ISSUE = "https://gitlab.com/team/repo/-/issues/7"
MR = "https://gitlab.com/team/repo/-/merge_requests/9"
ADMIN = "slack:U0ADMIN"


def _intake_start() -> DispatchAction:
    return DispatchAction(
        kind="agent",
        zone=AGENT_BY_KIND["issue_intake.admitted"],
        detail="start",
        payload={"issue_url": ISSUE, "auto_start": True},
    )


def _red_card() -> DispatchAction:
    return DispatchAction(kind="agent", zone=AGENT_BY_KIND["red_card.signal"], detail="red card", payload={"row_id": 5})


def _debug() -> DispatchAction:
    raw = owners_listing(branch="owner/fix-9", head="a" * 40)
    payload = {"pr_url": MR, "fix_kind": "ci_red", "head_sha": "a" * 40, "raw": raw}
    return DispatchAction(kind="agent", zone="t3:debug", detail="ci red", payload=payload)


def _persist(action: DispatchAction) -> list[Task]:
    errors: dict[str, str] = {}
    with (
        patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None),
        patch("teatree.loop.fix_dispatch._live_head", return_value=str(action.payload.get("head_sha") or "")),
    ):
        created = persist_agent_actions([action], errors=errors)
    assert errors == {}
    return created


class TestEveryStartOriginWaitsForTheAdmin(TestCase):
    def setUp(self) -> None:
        self.enterContext(owners_merge_requests_in_scope("team/repo"))

    def test_intake_starts_nothing_until_yes_then_plans(self) -> None:
        assert _persist(_intake_start()) == []
        ticket = Ticket.objects.get(issue_url=ISSUE)
        assert ticket.state == Ticket.State.NOT_STARTED
        assert not Task.objects.exists()

        approve_start(ticket, by=ADMIN, source=StartSource.CARD)

        [task] = _persist(_intake_start())
        assert task.phase == "planning"

    def test_a_red_card_schedules_no_corrective_work_until_yes(self) -> None:
        assert _persist(_red_card()) == []
        ticket = Ticket.objects.get(issue_url="redcard://signal/5")

        approve_start(ticket, by=ADMIN, source=StartSource.CARD)

        assert [task.phase for task in _persist(_red_card())] == ["planning"]

    def test_the_ship_loop_follows_up_our_own_open_merge_request_with_no_start_card(self) -> None:
        [task] = _persist(_debug())

        ticket = Ticket.objects.get(issue_url=MR)
        assert task.ticket_id == ticket.pk
        assert ticket.extra[ORIGIN_KEY] == OWN
        assert start_approval(ticket) is None

    def test_no_grant_autonomy_or_expedite_satisfies_the_gate(self) -> None:
        OwnerGrant.objects.record(
            quote="do anything", source="slack:C1:1.1", recorded_by="tests", witness=GrantWitness(quote_found=True)
        )
        _persist(_intake_start())
        expedite_rows(Ticket.objects.filter(issue_url=ISSUE))

        assert _persist(_intake_start()) == []
        assert start_refusal(Ticket.objects.get(issue_url=ISSUE)) is not None

    def test_never_holds_the_ticket_for_good_even_on_a_red_pipeline(self) -> None:
        _persist(_debug())
        ticket = Ticket.objects.get(issue_url=MR)
        before = set(Task.objects.values_list("pk", flat=True))

        refuse_start_forever(ticket, by=ADMIN)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert _persist(_debug()) == []
        assert set(Task.objects.values_list("pk", flat=True)) <= before


class TestTheRawCreateSitesAreGated(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=ISSUE, overlay="t3-teatree", role=Ticket.Role.AUTHOR)

    def test_a_critic_is_not_armed_on_an_unapproved_ticket(self) -> None:
        armed = CriticDispatch.enqueue(ticket=self.ticket, transition="ship", head_sha="b" * 40, contract="c")

        assert armed is None
        assert not Task.objects.exists()

    def _cleared_review(self) -> tuple[Ticket, MergeClear]:
        review = Ticket.objects.create(issue_url=MR, overlay="t3-teatree", role=Ticket.Role.REVIEWER)
        clear = MergeClear.objects.create(
            ticket=review,
            pr_id=9,
            slug="team/repo",
            reviewed_sha="d" * 40,
            reviewer_identity="cold-reviewer-agent",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        return review, clear

    def test_the_merge_critic_starts_on_a_review_whose_head_someone_cleared_for_merge(self) -> None:
        review, _clear = self._cleared_review()

        armed = CriticDispatch.enqueue(ticket=review, transition="merge", head_sha="d" * 40, contract="c")

        assert armed is not None
        assert Task.objects.filter(ticket=review, phase="critic_reviewing").count() == 1
        assert start_refusal(review, phase="reviewing") is not None

    def test_a_spent_clearance_starts_no_critic(self) -> None:
        review, clear = self._cleared_review()
        MergeClear.objects.filter(pk=clear.pk).update(consumed_at=timezone.now())

        assert CriticDispatch.enqueue(ticket=review, transition="merge", head_sha="d" * 40, contract="c") is None
        assert not Task.objects.filter(ticket=review).exists()

    def test_child_tasks_are_not_spawned_on_an_unapproved_ticket(self) -> None:
        session = Session.objects.create(ticket=self.ticket, agent_id="x")
        parent = Task(ticket=self.ticket, session=session, phase="reviewing")

        with pytest.raises(StartNotApprovedError):
            parent.spawn_child_tasks(["repo"])

    def test_a_review_of_an_approved_ticket_merge_request_inherits_its_approval(self) -> None:
        PullRequest.objects.create(ticket=self.ticket, url=MR, repo="team/repo", iid="9")
        assert AutoReviewDispatch.enqueue(slug="team/repo", pr_id=9, head_sha="c" * 40, pr_url=MR) is None

        approve_start(self.ticket, by=ADMIN, source=StartSource.CARD)

        assert AutoReviewDispatch.enqueue(slug="team/repo", pr_id=9, head_sha="c" * 40, pr_url=MR) is not None


class TestAReviewStartsWithNoCardOnlyOnOurOwnOrAColleaguesRequest(TestCase):
    def _reviewer(self, **extra: str) -> Ticket:
        return Ticket.objects.create(issue_url=MR, overlay="t3-teatree", role=Ticket.Role.REVIEWER, extra=extra)

    def test_a_review_whose_merge_request_was_never_classed_is_held(self) -> None:
        reviewer = self._reviewer()

        assert start_refusal(reviewer) == (
            f"ticket {reviewer.pk} is a review: it has no start card and starts only when its author ticket "
            "is approved or it is classed as our own merge request or a colleague's request"
        )

    def test_a_review_of_our_own_merge_request_with_no_author_ticket_starts(self) -> None:
        assert start_refusal(self._reviewer(**{ORIGIN_KEY: OWN})) is None

    def test_never_holds_a_colleagues_review_for_good(self) -> None:
        reviewer = self._reviewer(**{ORIGIN_KEY: AUTOMATIC})
        assert start_refusal(reviewer) is None

        refuse_start_forever(reviewer, by=ADMIN)

        reviewer.refresh_from_db()
        assert start_refusal(reviewer) == f"an admin answered never on ticket {reviewer.pk}; it is not started again"


class TestTheStandingConversation(TestCase):
    def _origin(self, *, sent: float, level: AskerLevel = AskerLevel.ADMIN) -> WorkOrigin:
        return WorkOrigin(
            overlay="t3-teatree", channel="D1", slack_ts=f"{sent:.6f}", coalesced_ts=(), text="hi", level=level
        )

    def _dispatch(self, origin: WorkOrigin) -> Task:
        return dispatch_work(reading=work_reading("hi"), fingerprint="f", origin=origin, phase="coordinating")

    def test_a_live_admin_message_starts_its_task(self) -> None:
        assert self._dispatch(self._origin(sent=time.time())).phase == "coordinating"

    def test_a_replayed_admin_message_starts_nothing(self) -> None:
        with pytest.raises(StartNotApprovedError):
            self._dispatch(self._origin(sent=time.time() - 3 * 24 * 3600))
        assert not Task.objects.exists()

    def test_an_admin_message_with_an_invalid_timestamp_starts_nothing(self) -> None:
        with pytest.raises(StartNotApprovedError):
            self._dispatch(self._origin(sent=float("inf")))
        assert not Task.objects.exists()

    def test_a_colleague_message_starts_nothing(self) -> None:
        with pytest.raises(StartNotApprovedError):
            self._dispatch(self._origin(sent=time.time(), level=AskerLevel.COLLEAGUE))


def _captured(source: str = Directive.Source.CLI, provenance: str = "") -> Directive:
    event = (
        IncomingEvent.objects.create(
            source=IncomingEvent.Source.SLACK, actor="x", body="b", idempotency_key="slack:d:1", provenance=provenance
        )
        if provenance
        else None
    )
    return Directive.objects.capture("at most one open MR per repo", source=source, source_event=event)


class TestTheAdminsOwnDirectiveStartsByItself(TestCase):
    def setUp(self) -> None:
        register_slack_person(ADMIN.removeprefix("slack:"), superuser=True)

    def test_a_directive_in_the_admins_own_words_is_interpreted_with_no_start_card(self) -> None:
        directive = _captured()

        sweep()
        row = DirectiveDispatch.enqueue(directive=directive, contract="c")

        assert row is not None
        assert row.task is not None
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=START_TICKET_CARD).exists()

    def test_a_directive_from_anyone_else_waits_for_its_ratify_card_and_raises_no_start_card(self) -> None:
        directive = _captured(Directive.Source.INCOMING_EVENT, Provenance.PUBLIC)

        assert DirectiveDispatch.enqueue(directive=directive, contract="c") is None
        sweep()

        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=START_TICKET_CARD).exists()

    def test_a_start_card_an_earlier_image_raised_for_a_directive_row_is_withdrawn(self) -> None:
        directive = _captured(Directive.Source.INCOMING_EVENT, Provenance.PUBLIC)
        DirectiveDispatch.enqueue(directive=directive, contract="c")
        row = Ticket.objects.order_by("-pk").first()
        assert row is not None
        card = DeferredQuestion.objects.create(
            question="May I start this ticket?", dedupe_marker=f"{START_TICKET_CARD}{row.pk}:1", evidence={}
        )

        sweep()

        card.refresh_from_db()
        assert card.dismissed_at is not None
        assert not card.is_pending

    def test_the_yes_on_the_ratify_card_starts_the_implementation_with_no_second_card(self) -> None:
        directive = _captured(Directive.Source.INCOMING_EVENT, Provenance.PUBLIC)
        directive.record_interpretation(sketch_from_envelope(valid_envelope()), constraint_statement="one MR")
        question = DeferredQuestion.record("Ratify?", options_hash=f"directive_ratify:{directive.pk}")
        directive.ask_standing(question)
        answer_on_slack(question, "approve")
        directive.refresh_from_db()
        directive.admit()

        task = schedule_directive_implementation(directive)

        assert task is not None
        approval = start_approval(task.ticket) or {}
        assert approval.get("source") == StartSource.RATIFY_CARD
        sweep()
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=START_TICKET_CARD).exists()


class TestTheInteractiveDo(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=ISSUE, overlay="t3-teatree", role=Ticket.Role.AUTHOR)
        registry = {"an-overlay": stub_overlay(is_admin_login=lambda login: login == "an-admin")}
        self.enterContext(patch("teatree.core.intake.interactive_operator.get_all_overlays", return_value=registry))
        self.err = io.StringIO()

    def test_a_registered_admin_at_a_terminal_approves_the_start(self) -> None:
        with at_a_terminal("an-admin"):
            _approve_when_interactive(str(self.ticket.pk), err=self.err)

        self.ticket.refresh_from_db()
        approval = start_approval(self.ticket)
        assert approval is not None
        assert (approval["by"], approval["source"]) == ("operator:an-admin", StartSource.TERMINAL)

    def test_a_registered_admin_at_a_terminal_overrides_a_never_answer(self) -> None:
        refuse_start_forever(self.ticket, by=ADMIN)

        with at_a_terminal("an-admin"):
            _approve_when_interactive(str(self.ticket.pk), err=self.err)

        self.ticket.refresh_from_db()
        assert never_start(self.ticket) is None
        assert (start_approval(self.ticket) or {})["by"] == "operator:an-admin"

    def test_an_approval_already_recorded_is_kept(self) -> None:
        approve_start(self.ticket, by=ADMIN, source=StartSource.CARD)

        with at_a_terminal("an-admin"):
            _approve_when_interactive(str(self.ticket.pk), err=self.err)

        self.ticket.refresh_from_db()
        assert (start_approval(self.ticket) or {})["by"] == ADMIN

    def test_anyone_else_at_a_terminal_approves_nothing_and_is_told_why(self) -> None:
        with at_a_terminal("a-stranger"):
            _approve_when_interactive(str(self.ticket.pk), err=self.err)

        self.ticket.refresh_from_db()
        assert start_approval(self.ticket) is None
        assert "a-stranger is not a registered admin" in self.err.getvalue()

    def test_an_admin_shell_under_root_owned_login_services_approves_up_to_pid_1_or_a_namespace_edge(self) -> None:
        for label, chain, init in (
            ("ssh login up to pid 1", (Hop(), Hop(environ=None, uid=ROOT), Hop(environ=None, uid=ROOT)), True),
            ("kubectl exec", (Hop(),), False),
        ):
            ticket = Ticket.objects.create(issue_url=f"{ISSUE}-{label}", overlay="t3-teatree", role=Ticket.Role.AUTHOR)
            with self.subTest(label), at_a_terminal("an-admin", chain=chain, init=init):
                _approve_when_interactive(str(ticket.pk), err=self.err)

            assert (start_approval(Ticket.objects.get(pk=ticket.pk)) or {}).get("by") == "operator:an-admin"

    def test_a_run_of_our_own_above_a_root_process_or_anything_unread_approves_nothing(self) -> None:
        run = f"{RUN_TASK_ENV}=12\0".encode()
        for label, chain in (
            ("an agent shell above a root process", (Hop(), Hop(environ=None, uid=ROOT), Hop(environ=run))),
            ("an unreadable environment of our own", (Hop(), Hop(environ=None))),
            ("an unreadable status", (Hop(), Hop(status=False))),
        ):
            with self.subTest(label), at_a_terminal("an-admin", chain=chain):
                _approve_when_interactive(str(self.ticket.pk), err=self.err)

        self.ticket.refresh_from_db()
        assert start_approval(self.ticket) is None

    def test_a_headless_run_approves_nothing(self) -> None:
        with (
            patch.dict("os.environ", {RUN_TASK_ENV: "12"}),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
        ):
            _approve_when_interactive(str(self.ticket.pk), err=self.err)

        self.ticket.refresh_from_db()
        assert start_approval(self.ticket) is None
        assert self.err.getvalue() == ""


class TestAnE2eRunOnAnOpenMergeRequestStartsNoWork(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=ISSUE, overlay="t3-teatree", role=Ticket.Role.AUTHOR)

    def _open_merge_request(self, state: str = PullRequest.State.OPEN) -> None:
        PullRequest.objects.create(ticket=self.ticket, url=MR, repo="team/repo", iid="9", state=state)

    def test_an_e2e_run_with_no_open_merge_request_waits_for_the_card(self) -> None:
        assert start_refusal(self.ticket, phase="e2e") == (
            f"ticket {self.ticket.pk} is held: its start card is not raised yet"
        )

    def test_an_e2e_run_on_an_open_merge_request_needs_no_card_and_other_phases_still_do(self) -> None:
        self._open_merge_request()

        assert start_refusal(self.ticket, phase="e2e") is None
        assert start_refusal(self.ticket, phase="coding") is not None

    def test_a_merged_or_closed_merge_request_proves_nothing_to_run_on(self) -> None:
        for state in (PullRequest.State.MERGED, PullRequest.State.CLOSED):
            with self.subTest(state=state):
                PullRequest.objects.all().delete()
                self._open_merge_request(state)

                assert start_refusal(self.ticket, phase="e2e") is not None

    def test_an_admins_never_still_holds_the_e2e_run(self) -> None:
        self._open_merge_request()
        refuse_start_forever(self.ticket, by=ADMIN)

        assert start_refusal(self.ticket, phase="e2e") == (
            f"an admin answered never on ticket {self.ticket.pk}; it is not started again"
        )
