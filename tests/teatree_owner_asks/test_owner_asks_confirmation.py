"""An owner ask builds only after an admin confirms the factory's reading."""

import datetime as dt
import json
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.db.models import QuerySet
from django.utils import timezone

from teatree.agents.dispatch_refusal import pre_harness_refusal
from teatree.core import notify
from teatree.core.backend_protocols import PrOpenState
from teatree.core.gates.plan_gate import check_plan_artifact
from teatree.core.modelkit.phase_tools import tools_for_phase
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import PullRequest, Session, Task
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.errors import NoPlanArtifactError
from teatree.core.models.plan_decision import PLAN_MISSING_PREFIX
from teatree.core.models.task_handoff import schedule_resume
from teatree.core.models.trivial_plan_skip import mark_trivial_plan_skip
from teatree.core.owner_dm.admin_card_limits import remind_once_a_day
from teatree.loop.owner_card_answer import answer_cards_as_owner
from teatree.loop.question_drain import drain_pending_questions
from teatree.loop.tick_recovery import _reap_stale_task_claims
from teatree.ops.models import Operator
from teatree.ops.models.owner_ask import Evidence, OwnerAsk, OwnerAskVersion
from teatree.ops.models.owner_ask_dispatch import OwnerAskDispatch
from teatree.ops.models.owner_ask_message import OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import Actor, AskState, EventKind, RefKind, VersionKind, VersionStatus
from teatree.ops.models.owner_proof import OwnerProof
from teatree.owner_asks.cards import MARKER_PREFIX, ask_for_input
from tests._card_options import check_offered_choices
from tests._loop_principal_env import pinned_loop_principal
from tests._owner_ask_kit import (
    ONE_CHANGELOG_REQUEST,
    OWNER_SLACK_ID,
    OwnerWithTheLoopOnTestCase,
    asks,
    confirmed,
    core_agrees_on_the_owner,
    filed_ask,
    owner_dm,
    owner_proof,
    raised_obligation,
    says_and_files,
    tick,
)
from tests.factories import PullRequestFactory, TicketFactory, record_test_plan

DOES = "Keep one changelog that lists every change."
DOES_NOT = "Rewrite older entries or open a merge request."
TOUCHES = "The changelog page, in the docs folder only."
YES = "yes, build it"
NO = "no, drop it"
CORRECTION = "Only the changes a customer can see, please."
SECOND_ADMIN_ID = "U0SECOND"


def restate(ask: OwnerAsk, **parts: str) -> tuple[int, str]:
    reading = {"does": DOES, "does-not": DOES_NOT, "touches": TOUCHES, **parts}
    return asks("restate", str(ask.pk), *(arg for name, value in reading.items() for arg in (f"--{name}", value)))


def worker_of(ask: OwnerAsk) -> Task:
    ask.refresh_from_db()
    assert ask.task is not None
    return ask.task


def finish(task: Task) -> None:
    Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)


def tasks_on(ask: OwnerAsk, phase: str) -> QuerySet[Task]:
    return Task.objects.filter(ticket__issue_url__endswith=f"#owner-ask={ask.pk}", phase=phase)


def cards_of(ask: OwnerAsk) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER_PREFIX}{ask.pk}:").order_by("pk"))


def restated_ask() -> tuple[OwnerAsk, DeferredQuestion]:
    """An ask whose restating worker wrote its reading and finished, and the one card the next tick raised."""
    ask = filed_ask()
    tick()
    restate(ask)
    finish(worker_of(ask))
    tick()
    (card,) = cards_of(ask)
    return ask, card


def answer_as(card: DeferredQuestion, answer: str, *, slack_id: str = OWNER_SLACK_ID) -> None:
    assert card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
    DeferredQuestionAudit.objects.create(question=card, action="answered", resolver_id=f"slack:{slack_id}")


def answered_and_applied(card: DeferredQuestion, answer: str, *, slack_id: str = OWNER_SLACK_ID) -> None:
    answer_as(card, answer, slack_id=slack_id)
    with core_agrees_on_the_owner():
        tick()


def answered_in_the_owners_own_session(card: DeferredQuestion, answer: str, *, session_id: str) -> None:
    with (
        patch.object(notify, "resolve_owner_dm_backend", return_value=(None, None)),
        pinned_loop_principal(session_id),
        core_agrees_on_the_owner(),
    ):
        call_command("questions", "answer-as-owner", card.pk, answer, stdout=StringIO(), stderr=StringIO())
        tick()


def answered_by_a_signed_in_admin(card: DeferredQuestion, answer: str, *, person: str) -> None:
    with patch.object(notify, "resolve_owner_dm_backend", return_value=(None, None)), core_agrees_on_the_owner():
        outcome = answer_cards_as_owner([card.pk], answer, answered_by=person)
        tick()
    assert outcome.answered == (card.pk,)


def confirmed_ask() -> OwnerAsk:
    ask, card = restated_ask()
    answered_and_applied(card, YES)
    ask.refresh_from_db()
    return ask


def assert_still_unconfirmed(ask: OwnerAsk) -> None:
    ask.refresh_from_db()
    assert ask.state == AskState.ASKED
    assert ask.in_force_version().number == 1
    assert not tasks_on(ask, "debugging")


class ThreadOf:
    def __init__(self, replies: list[dict[str, str]]) -> None:
        self.replies = replies

    def fetch_thread_replies(self, **_thread: str) -> list[dict[str, str]]:
        return self.replies


def reply(user: str, text: str) -> dict[str, str]:
    return {"ts": f"{timezone.now().timestamp() + 5:.6f}", "user": user, "text": text}


class TestTheWorkerOfAnUnconfirmedAskCannotBuild(OwnerWithTheLoopOnTestCase):
    def test_it_is_a_restating_task_whose_tools_cannot_write_and_whose_brief_says_to_restate(self) -> None:
        ask = filed_ask()

        tick()

        task = worker_of(ask)
        assert task.phase == "restating"
        assert not {"write_file", "edit_file"} & tools_for_phase(task.phase)
        assert f"asks restate {ask.pk}" in task.execution_reason
        assert pre_harness_refusal(task, phase=task.phase) is None

    def test_a_build_task_on_its_row_is_refused_for_the_missing_plan_and_passes_once_the_reading_is_confirmed(
        self,
    ) -> None:
        ask, card = restated_ask()
        row = worker_of(ask).ticket
        build = Task.objects.create(ticket=row, session=Session.objects.create(ticket=row), phase="debugging")

        refusal = pre_harness_refusal(build, phase="debugging")
        with pytest.raises(NoPlanArtifactError):
            schedule_resume(build, answer="go on")
        answered_and_applied(card, YES)

        assert refusal is not None
        assert refusal.startswith(PLAN_MISSING_PREFIX)
        assert pre_harness_refusal(build, phase="debugging") is None

    def test_the_refusal_of_a_reading_waiting_for_the_person_names_the_wait_not_a_plan_a_hand_record_cannot_give(
        self,
    ) -> None:
        ask, _card = restated_ask()
        row = worker_of(ask).ticket
        record_test_plan(row)
        mark_trivial_plan_skip(row, reason="one-line constant bump")
        build = Task.objects.create(ticket=row, session=Session.objects.create(ticket=row), phase="debugging")

        refusal = pre_harness_refusal(build, phase="debugging") or ""
        with pytest.raises(NoPlanArtifactError) as gate:
            check_plan_artifact(row)

        for message in (refusal, str(gate.value)):
            assert f"ask:{ask.pk} waits for an active admin's answer" in message
        assert refusal.startswith(PLAN_MISSING_PREFIX)

    def test_the_refusal_of_an_ask_with_no_reading_yet_names_the_restate_command(self) -> None:
        ask = filed_ask()
        tick()
        row = worker_of(ask).ticket
        build = Task.objects.create(ticket=row, session=Session.objects.create(ticket=row), phase="debugging")

        refusal = pre_harness_refusal(build, phase="debugging") or ""
        with pytest.raises(NoPlanArtifactError) as gate:
            check_plan_artifact(row)

        for message in (refusal, str(gate.value)):
            assert f"asks restate {ask.pk} --does" in message
        assert refusal.startswith(PLAN_MISSING_PREFIX)


class TestRestatingAnAsk(OwnerWithTheLoopOnTestCase):
    def test_an_input_card_survives_the_closure_of_its_displayed_merge_request(self) -> None:
        ticket = TicketFactory()
        ask = says_and_files(ticket=ticket)
        request = PullRequestFactory(
            ticket=ticket, url="https://github.com/example/widgets/pull/42", repo="example/widgets", iid="42"
        )
        card = ask_for_input(ask, "Which date should the export show?")
        assert card.evidence["about"]["url"] == request.url
        request.mark_closed()
        request.save()
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED):
            drain_pending_questions([card])
        card.refresh_from_db()
        assert card.is_pending

    def test_the_ticketless_restatement_retires_on_the_open_merge_request_the_admin_named(self) -> None:
        url = "https://github.com/example/widgets/pull/42"
        message = owner_dm("1730000000.000100", text=f"{ONE_CHANGELOG_REQUEST} See {url}.")
        ask = OwnerAskMessage.objects.get(pending_chat_injection=message).file(summary="Patch the export")
        tick()
        restate(ask)
        finish(worker_of(ask))
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED):
            tick()
        (card,) = cards_of(ask)
        assert ask.ticket_id is None
        assert card.is_pending
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.OPEN):
            tick()
        card.refresh_from_db()
        assert card.resolved_via == DeferredQuestion.ResolvedVia.STALE
        assert ask.versions.filter(status=VersionStatus.PROPOSED).exists()

    def test_the_restatement_retires_when_its_worker_ticket_has_an_open_merge_request(self) -> None:
        ask, card = restated_ask()
        ask.refresh_from_db()
        assert ask.task is not None
        assert ask.ticket_id is None
        request = PullRequestFactory(ticket=ask.task.ticket)
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.UNKNOWN):
            tick()
        card.refresh_from_db()
        assert card.is_pending

        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.OPEN) as read:
            tick()
        assert request.url in [call.args[0] for call in read.call_args_list]
        card.refresh_from_db()
        assert card.resolved_via == DeferredQuestion.ResolvedVia.STALE
        assert ask.versions.filter(status=VersionStatus.PROPOSED).exists()

    def test_only_the_restatement_of_work_with_an_open_merge_request_retires(self) -> None:
        ask, card = restated_ask()
        ticket = TicketFactory()
        ask.ticket = ticket
        ask.save(update_fields=["ticket"])
        PullRequestFactory()
        request = PullRequestFactory(ticket=ticket, state=PullRequest.State.CLOSED)
        tick()
        card.refresh_from_db()
        assert card.is_pending

        request.state = PullRequest.State.OPEN
        request.save(update_fields=["state"])
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.OPEN):
            tick()
            tick()
        card.refresh_from_db()
        assert card.resolved_via == DeferredQuestion.ResolvedVia.STALE
        assert card.answered_at is None
        assert cards_of(ask) == [card]
        assert ask.versions.filter(status=VersionStatus.PROPOSED).exists()

    def test_one_reading_gets_exactly_one_card_that_quotes_it_and_no_second_worker_starts_while_it_waits(self) -> None:
        ask = filed_ask()
        tick()

        code, out = restate(ask)
        finish(worker_of(ask))
        tick()
        tick()

        (card,) = cards_of(ask)
        proposed = ask.versions.get(status=VersionStatus.PROPOSED)
        quoted = card.evidence["quoted"]
        assert (code, proposed.kind, proposed.author) == (0, "restatement", Actor.AGENT)
        assert f"ask:{ask.pk} v2" in out
        assert all(part in quoted for part in (DOES, DOES_NOT, TOUCHES))
        assert [option["label"] for option in json.loads(card.options_json)] == [YES, NO]
        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1
        assert not ask.events.filter(kind=EventKind.WORKER_LOST).exists()
        assert not tasks_on(ask, "debugging")

    def test_a_restatement_that_breaks_a_rule_is_refused_and_leaves_no_version(self) -> None:
        ask = filed_ask()
        tick()
        refused = {
            "blank part": ({"does": "  "}, "does"),
            "run of the owner's words inside a longer part": (
                {"does": f"First, {ONE_CHANGELOG_REQUEST} Then wait for the person."},
                "owner's words",
            ),
            "reading the card would drop": ({"touches": "word " * 8000}, "card"),
        }

        for name, (parts, reason) in refused.items():
            with self.subTest(name), pytest.raises(CommandError, match=f"refused.*{reason}"):
                restate(ask, **parts)

        assert ask.versions.count() == 1

    def test_a_reading_that_repeats_a_short_ask_is_refused_whichever_part_carries_it(self) -> None:
        short_ask = "Fix the red pipeline on main."
        ask = filed_ask(short_ask)
        tick()

        for part in ("does", "does-not", "touches"):
            with self.subTest(part), pytest.raises(CommandError, match=r"refused.*owner's words"):
                restate(ask, **{part: short_ask})

        assert ask.versions.count() == 1

    def test_a_second_reading_while_one_waits_a_confirmed_ask_a_closed_ask_and_an_obligation_are_refused(self) -> None:
        waiting, _card = restated_ask()
        confirmed = confirmed_ask()
        closed = filed_ask()
        with core_agrees_on_the_owner():
            closed.withdraw(owner_proof())
        obligation = raised_obligation()
        cases = {
            "one already waits": (waiting, "waits"),
            "it is confirmed": (confirmed, "confirmed"),
            "it is closed": (closed, "closed"),
            "it is an obligation": (obligation, "obligation"),
        }

        for name, (ask, reason) in cases.items():
            with self.subTest(name), pytest.raises(CommandError, match=f"refused.*{reason}"):
                restate(ask)


def plan_of(ask: OwnerAsk) -> str:
    return json.loads(asks("show", str(ask.pk), "--json")[1])["plan"]


class TestAskShowNamesWhereTheConfirmationStands(OwnerWithTheLoopOnTestCase):
    def test_an_ask_with_no_reading_yet_says_nothing_is_built_and_the_text_view_carries_the_line(self) -> None:
        ask = filed_ask()
        tick()

        line = "no reading is confirmed, so nothing is built yet"
        assert plan_of(ask) == line
        assert f"  {line}" in asks("show", str(ask.pk))[1]

    def test_a_reading_waiting_for_the_person_says_it_waits_for_the_yes_and_the_text_view_carries_the_line(
        self,
    ) -> None:
        ask, _card = restated_ask()

        line = "waits for the person's yes to the reading it was restated as"
        assert plan_of(ask) == line
        assert f"  {line}" in asks("show", str(ask.pk))[1]

    def test_a_declined_reading_is_unconfirmed_again_until_a_new_one_is_written(self) -> None:
        ask, card = restated_ask()
        answered_and_applied(card, CORRECTION)

        assert plan_of(ask) == "no reading is confirmed, so nothing is built yet"

    def test_an_obligation_has_no_plan_line_because_it_needs_no_confirmation(self) -> None:
        obligation = raised_obligation()

        assert plan_of(obligation) == ""
        assert "confirmed" not in asks("show", str(obligation.pk))[1]


class TestAnAdminsAnswer(OwnerWithTheLoopOnTestCase):
    def test_each_emitted_restatement_choice_settles_the_proposed_reading(self) -> None:
        ask, card = restated_ask()

        def check(label: str) -> None:
            answered_and_applied(card, label)
            ask.refresh_from_db()
            if label == YES:
                accepted = ask.events.get(kind=EventKind.VERSION_ACCEPTED)
                (build,) = tasks_on(ask, "debugging")
                assert (ask.state, ask.in_force_version().kind) == (AskState.PLANNED, "restatement")
                assert f"slack:{OWNER_SLACK_ID}" in accepted.observed
                assert abs(timezone.now() - accepted.created_at) < dt.timedelta(minutes=5)
                assert pre_harness_refusal(build, phase="debugging") is None
                assert all(part in build.execution_reason for part in (DOES, DOES_NOT, TOUCHES))
                assert f"slack:{OWNER_SLACK_ID}" in build.execution_reason
            elif label == NO:
                assert ask.state == AskState.WITHDRAWN
                assert not tasks_on(ask, "debugging")
                assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1
            else:
                pytest.fail(f"No restatement outcome for {label}")

        check_offered_choices(card, check)

    def test_a_yes_that_hit_a_database_error_is_applied_by_the_next_tick_and_raises_no_second_card(self) -> None:
        ask, card = restated_ask()
        answer_as(card, YES)
        real_accept, calls = OwnerAskVersion.accept, []

        def locked_once(version: OwnerAskVersion, proof: OwnerProof, *, observed: str = "") -> None:
            calls.append(version.pk)
            if len(calls) == 1:
                msg = "canceling statement due to lock timeout"
                raise OperationalError(msg)
            real_accept(version, proof, observed=observed)

        with core_agrees_on_the_owner(), patch.object(OwnerAskVersion, "accept", locked_once):
            tick()
            tick()

        ask.refresh_from_db()
        assert (ask.state, len(cards_of(ask)), len(calls)) == (AskState.PLANNED, 1, 2)

    def test_another_active_admin_confirms_in_their_own_name(self) -> None:
        ask, card = restated_ask()
        Operator.objects.create(gitlab_handle="second-admin", role="admin", slack_id=SECOND_ADMIN_ID)

        answered_and_applied(card, YES, slack_id=SECOND_ADMIN_ID)

        assert f"slack:{SECOND_ADMIN_ID}" in ask.events.get(kind=EventKind.VERSION_ACCEPTED).observed
        assert tasks_on(ask, "debugging").count() == 1

    def test_an_admins_yes_from_their_own_session_confirms_whether_or_not_the_session_is_named(self) -> None:
        for name, session_id in {"a named session": "sess-owner", "no session id": ""}.items():
            with self.subTest(name):
                ask, card = restated_ask()

                answered_in_the_owners_own_session(card, YES, session_id=session_id)

                ask.refresh_from_db()
                assert (ask.state, tasks_on(ask, "debugging").count()) == (AskState.PLANNED, 1)
                assert f"slack:{OWNER_SLACK_ID}" in ask.events.get(kind=EventKind.VERSION_ACCEPTED).observed

    def test_a_signed_in_admins_yes_over_the_question_tool_confirms_in_their_own_name(self) -> None:
        ask, card = restated_ask()
        Operator.objects.create(gitlab_handle="Second-Admin", role="admin", slack_id=SECOND_ADMIN_ID)

        answered_by_a_signed_in_admin(card, YES, person="gitlab:second-admin")

        ask.refresh_from_db()
        assert (ask.state, tasks_on(ask, "debugging").count()) == (AskState.PLANNED, 1)
        assert f"slack:{SECOND_ADMIN_ID}" in ask.events.get(kind=EventKind.VERSION_ACCEPTED).observed

    def test_a_yes_typed_in_the_cards_thread_confirms_too(self) -> None:
        ask, card = restated_ask()
        assert card.mark_mirrored(channel="C0ADMIN", slack_ts="1730000000.000100")
        card.mark_stale("drained after three escalations", resolver_id="question_drain")

        with (
            patch(
                "teatree.owner_asks.cards.messaging_from_overlay",
                return_value=ThreadOf([reply(OWNER_SLACK_ID, "yes")]),
            ),
            core_agrees_on_the_owner(),
        ):
            tick()
            tick()

        ask.refresh_from_db()
        assert (ask.state, tasks_on(ask, "debugging").count()) == (AskState.PLANNED, 1)
        assert len(cards_of(ask)) == 1

    def test_the_owners_own_direct_message_confirms_it_and_the_plan_line_names_who_and_when(self) -> None:
        ask, _card = restated_ask()
        owner_dm("1730000000.000500", text=f"accept ask {ask.pk} v2")

        with core_agrees_on_the_owner():
            call_command("asks", "ack", str(ask.pk), "--message", "1730000000.000500", "--accept-version", "2")
            tick()
            shown = asks("show", str(ask.pk))[1]

        ask.refresh_from_db()
        assert ask.state == AskState.PLANNED
        assert tasks_on(ask, "debugging").count() == 1
        assert f"confirmed by slack:{OWNER_SLACK_ID}" in shown

    def test_a_correction_declines_the_reading_and_a_new_restating_worker_restates_before_anything_builds(self) -> None:
        ask, card = restated_ask()

        answered_and_applied(card, CORRECTION)

        ask.refresh_from_db()
        second = worker_of(ask)
        assert ask.state == AskState.ASKED
        assert ask.versions.get(number=2).status == VersionStatus.SUPERSEDED
        assert second.phase == "restating"
        assert f"card:{card.pk}" in second.execution_reason
        assert not tasks_on(ask, "debugging")

        restate(ask, does=CORRECTION)
        finish(second)
        tick()
        (_first, corrected) = cards_of(ask)
        assert not tasks_on(ask, "debugging")
        answered_and_applied(corrected, YES)
        (build,) = tasks_on(ask, "debugging")
        assert CORRECTION in build.execution_reason

    def test_a_yes_or_a_no_with_a_condition_is_a_correction_that_neither_builds_nor_withdraws(self) -> None:
        for answer in ("yes, but only the changes that carry a label", "no, keep it but touch fewer repositories"):
            with self.subTest(answer):
                ask, card = restated_ask()

                answered_and_applied(card, answer)

                assert_still_unconfirmed(ask)
                assert ask.versions.get(number=2).status == VersionStatus.SUPERSEDED
                assert worker_of(ask).phase == "restating"


class TestSomeoneWhoCannotConfirmReleasesNothing(OwnerWithTheLoopOnTestCase):
    def test_no_answer_that_is_not_an_active_admins_own_confirms_the_reading(self) -> None:
        Operator.objects.create(gitlab_handle="gone-admin", role="admin", slack_id="U0GONE", active=False)
        via = DeferredQuestion.ResolvedVia
        answers = {
            "a policy default": (via.POLICY, "policy:default"),
            "an agent": (via.AGENT, "agent:coordinator"),
            "an inactive admin": (via.SLACK, "slack:U0GONE"),
            "a signed-in admin the registry deactivated": (via.OPERATOR, "operator:gitlab:gone-admin"),
            "a person who is no admin": (via.PERSON, "slack:U0PERSON"),
            "someone unknown to the registry": (via.SLACK, "slack:U0STRANGER"),
        }

        for name, (resolved_via, resolver) in answers.items():
            with self.subTest(name):
                ask, card = restated_ask()
                assert card.apply_answer(YES, resolved_via=resolved_via) is not None
                DeferredQuestionAudit.objects.create(question=card, action="answered", resolver_id=resolver)

                with core_agrees_on_the_owner():
                    tick()

                assert_still_unconfirmed(ask)
                assert ask.events.filter(kind=EventKind.NOT_APPLIED).count() == 1

    def test_a_refused_answer_is_asked_again_and_an_admins_yes_on_the_new_card_confirms_it(self) -> None:
        ask, refused = restated_ask()

        answered_and_applied(refused, YES, slack_id="U0STRANGER")

        assert_still_unconfirmed(ask)
        assert cards_of(ask)[0] == refused
        (again,) = [card for card in cards_of(ask) if card.answered_at is None and card.dismissed_at is None]
        answered_and_applied(again, YES)
        ask.refresh_from_db()
        assert ask.state == AskState.PLANNED
        assert tasks_on(ask, "debugging").count() == 1

    def test_a_reply_in_the_cards_thread_from_anyone_but_an_admin_confirms_nothing(self) -> None:
        ask, card = restated_ask()
        assert card.mark_mirrored(channel="C0ADMIN", slack_ts="1730000000.000100")
        card.mark_stale("drained after three escalations", resolver_id="question_drain")

        with (
            patch(
                "teatree.owner_asks.cards.messaging_from_overlay",
                return_value=ThreadOf([reply("U0STRANGER", YES)]),
            ),
            core_agrees_on_the_owner(),
        ):
            tick()

        assert_still_unconfirmed(ask)


class TestNothingButAnAnswerStartsTheBuild(OwnerWithTheLoopOnTestCase):
    def assert_waiting(self, ask: OwnerAsk) -> None:
        assert_still_unconfirmed(ask)
        assert ask.versions.get(number=2).status == VersionStatus.PROPOSED
        assert len(cards_of(ask)) == 1
        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1

    def test_a_stale_requeue_leaves_it_waiting(self) -> None:
        ask, _card = restated_ask()
        OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=timezone.now() - dt.timedelta(hours=48))

        tick()

        self.assert_waiting(ask)
        assert ask.events.filter(kind=EventKind.STALE).count() == 1

    def test_a_stalled_requeue_leaves_it_waiting(self) -> None:
        ask, _card = restated_ask()

        assert ask.requeue_as_stalled(since=timezone.now() - dt.timedelta(hours=1)) is not None
        tick()

        self.assert_waiting(ask)

    def test_a_lost_worker_is_replaced_by_one_that_restates_never_one_that_builds(self) -> None:
        ask = filed_ask()
        tick()
        Task.objects.filter(pk=worker_of(ask).pk).update(status=Task.Status.FAILED)

        tick()

        replacement = worker_of(ask)
        assert replacement.phase == "restating"
        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 2
        assert not tasks_on(ask, "debugging")

    def test_a_build_worker_refused_for_the_missing_plan_is_replaced_by_one_that_restates(self) -> None:
        ask = filed_ask()
        tick()
        legacy = worker_of(ask)
        Task.objects.filter(pk=legacy.pk).update(
            phase="debugging", status=Task.Status.FAILED, failure_kind=FailureKind.PLAN_MISSING
        )

        tick()

        replacement = worker_of(ask)
        assert (replacement.pk != legacy.pk, replacement.phase) == (True, "restating")
        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 2

    def test_a_deploys_recovery_chain_plans_nothing_and_builds_nothing(self) -> None:
        ask, _card = restated_ask()
        row = worker_of(ask).ticket
        failed = Task.objects.create(ticket=row, session=Session.objects.create(ticket=row), phase="debugging")
        failed.fail(reason=f"{PLAN_MISSING_PREFIX}refused", by_holder=False)

        _reap_stale_task_claims({})
        tick()

        ask.refresh_from_db()
        assert ask.state == AskState.ASKED
        assert len(cards_of(ask)) == 1
        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1
        assert not tasks_on(ask, "planning")
        assert not tasks_on(ask, "debugging").exclude(pk=failed.pk)

    def test_resuming_the_restating_worker_never_creates_a_build(self) -> None:
        ask, _card = restated_ask()

        resumed = schedule_resume(worker_of(ask), answer="carry on")

        assert resumed.phase == "restating"
        self.assert_waiting(ask)

    def test_a_card_reminder_leaves_it_waiting_and_a_drained_card_is_only_asked_again(self) -> None:
        ask, card = restated_ask()
        assert card.mark_mirrored(channel="C0ADMIN", slack_ts="1730000000.000100")

        backend = MagicMock()
        backend.get_permalink.return_value = "https://acme.slack.com/archives/C0ADMIN/p1730000000000100"

        with patch("teatree.core.owner_dm.admin_card_limits.notify_user_outcome") as notify:
            remind_once_a_day(backend, channel="C0ADMIN")
        card.mark_stale("drained after three escalations", resolver_id="question_drain")
        with (
            patch("teatree.owner_asks.cards.messaging_from_overlay", return_value=ThreadOf([])),
            core_agrees_on_the_owner(),
        ):
            tick()
            tick()

        assert notify.called
        assert_still_unconfirmed(ask)
        assert ask.versions.get(number=2).status == VersionStatus.PROPOSED
        assert len(cards_of(ask)) == 2
        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1


class TestAConfirmedAskIsNotAskedAgain(OwnerWithTheLoopOnTestCase):
    def test_a_build_worker_that_dies_is_replaced_by_another_build_worker_and_no_second_card_is_raised(self) -> None:
        ask = confirmed_ask()
        (first,) = tasks_on(ask, "debugging")
        Task.objects.filter(pk=first.pk).update(status=Task.Status.FAILED)

        tick()
        tick()

        assert tasks_on(ask, "debugging").count() == 2
        assert tasks_on(ask, "restating").count() == 1
        assert len(cards_of(ask)) == 1

    def test_a_restating_task_still_alive_is_not_adopted_as_the_worker_of_a_confirmed_ask(self) -> None:
        ask = filed_ask()
        tick()
        first = worker_of(ask)
        schedule_resume(first, answer="carry on")
        finish(first)

        confirmed(ask)
        tick()

        assert tasks_on(ask, "debugging").count() == 1

    def test_resuming_the_build_worker_raises_no_card_and_no_restating_worker(self) -> None:
        ask = confirmed_ask()
        (build,) = tasks_on(ask, "debugging")
        finish(build)

        resumed = schedule_resume(build, answer="carry on")
        tick()

        assert resumed.phase == "debugging"
        assert len(cards_of(ask)) == 1
        assert tasks_on(ask, "restating").count() == 1

    def test_an_accepted_narrowing_makes_it_unconfirmed_again_so_it_is_restated_asked_once_more_and_built_on_the_yes(
        self,
    ) -> None:
        ask = confirmed_ask()
        narrowing = ask.propose_version(VersionKind.NARROW, "Only the labelled changes.", author=Actor.AGENT)
        tick()
        narrow_card = next(card for card in cards_of(ask) if card.dedupe_marker.endswith(f":{narrowing.number}"))
        answered_and_applied(narrow_card, "accept")
        (build,) = tasks_on(ask, "debugging")
        assert (pre_harness_refusal(build, phase="debugging") or "").startswith(PLAN_MISSING_PREFIX)
        Task.objects.filter(pk=build.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.PLAN_MISSING)

        tick()

        ask.refresh_from_db()
        assert ask.in_force_version().kind == VersionKind.NARROW
        assert tasks_on(ask, "restating").count() == 2
        with pytest.raises(CommandError, match=r"refused.*build"):
            asks_evidence_forge_mr(ask)
        restate(ask)
        finish(worker_of(ask))
        tick()
        assert len(cards_of(ask)) == 3
        answered_and_applied(cards_of(ask)[2], YES)
        assert tasks_on(ask, "debugging").count() == 2


def asks_evidence_forge_mr(ask: OwnerAsk) -> None:
    call_command(
        "asks",
        "evidence",
        str(ask.pk),
        "--kind",
        "forge_mr",
        "--ref",
        "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/9",
        stdout=StringIO(),
    )


class TestAnAskThatBuildsNothing(OwnerWithTheLoopOnTestCase):
    def test_a_report_walks_it_to_delivered_with_no_restatement_no_card_and_no_build(self) -> None:
        ask = filed_ask()
        tick()
        report = "/tmp/report-of-the-owner-ask.txt"
        Path(report).write_text("The status is green.", encoding="utf-8")

        for state in (AskState.PLANNED, AskState.IN_FLIGHT):
            ask.advance(state, Evidence(RefKind.NOTE, "read the status"), actor=Actor.AGENT)
        call_command(
            "asks", "evidence", str(ask.pk), "--kind", "file", "--ref", report, "--to", "delivered", stdout=StringIO()
        )
        tick()

        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED
        assert not ask.versions.filter(kind="restatement").exists()
        assert not [card for card in cards_of(ask) if "build" in card.question]
        assert not tasks_on(ask, "debugging")

    def test_a_merge_request_as_evidence_and_an_interactive_agent_taking_it_are_refused_while_unconfirmed(self) -> None:
        ask = filed_ask()
        tick()

        with pytest.raises(CommandError, match=r"refused.*restate"):
            asks_evidence_forge_mr(ask)
        with pytest.raises(CommandError, match=r"refused.*restate"):
            call_command("asks", "link", str(ask.pk), "--agent-id", "interactive-1", stdout=StringIO())

        ask.refresh_from_db()
        assert ask.agent_id == ""

    def test_a_confirmed_ask_takes_an_interactive_agent(self) -> None:
        ask = confirmed_ask()

        call_command("asks", "link", str(ask.pk), "--agent-id", "interactive-1", stdout=StringIO())

        ask.refresh_from_db()
        assert ask.agent_id == "interactive-1"
