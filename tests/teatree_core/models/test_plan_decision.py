"""The plan decision: an implementing phase needs a recorded plan or skip-planning.

Symmetric must-refuse / must-allow, mirroring ``test_plan_gate.py``: the check is
useless if it only ever passes, and harmful if it refuses a reviewer or a planner.
"""

import json
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agents.dispatch_refusal import pre_harness_refusal
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.factory.ticket_next_step import schedule_for_state
from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.gates.plan_gate import check_plan_artifact
from teatree.core.modelkit.phases import (
    CANONICAL_PHASES,
    IMPLEMENTING_PHASES,
    IMPLEMENTING_SUBAGENTS,
    SUBAGENT_BY_PHASE,
)
from teatree.core.models import RedMrFixAttempt, Session, Task, Ticket
from teatree.core.models.errors import NoPlanArtifactError, TaskMintRefusedError
from teatree.core.models.plan_decision import (
    CADENCE_ANCHOR_REFUSED_PREFIX,
    MESSAGE_ROW_REFUSED_PREFIX,
    OWN_MR_FIX_ROUND_MARKER,
    PLAN_MISSING_PREFIX,
    has_adequate_plan,
    has_plan_decision,
    non_work_item_refusal,
    plan_missing_refusal,
)
from teatree.core.models.row_plan_store import ROW_PLAN_STORES, register_row_plans
from teatree.core.models.task_handoff import schedule_card_discussion, schedule_resume
from teatree.core.models.trivial_plan_skip import mark_trivial_plan_skip
from teatree.utils.url_slug import DIRECTIVE_IMPL_ANCHOR_PREFIX, SYNTHETIC_LOOP_UMBRELLA_URL
from tests.factories import _FORTY_HEX, TEST_ADEQUACY, loop_schedule_row, record_test_plan

_FORGE_ISSUE = "https://gitlab.com/team/repo/-/issues/9"


def _ticket() -> Ticket:
    return Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR)


class TestImplementingPhaseSet:
    def test_derived_set_is_exactly_the_four_named_agents_phases(self) -> None:
        expected = {phase for (_role, phase), agent in SUBAGENT_BY_PHASE.items() if agent in IMPLEMENTING_SUBAGENTS}
        assert expected == IMPLEMENTING_PHASES
        assert expected == {"coding", "testing", "e2e", "debugging"}

    def test_read_only_and_coordinating_agents_are_not_implementing(self) -> None:
        assert "t3:reviewer" not in IMPLEMENTING_SUBAGENTS
        assert "t3:planner" not in IMPLEMENTING_SUBAGENTS
        assert "t3:shipper" not in IMPLEMENTING_SUBAGENTS


class TestRefusesAnUnplannedImplementingDispatch(TestCase):
    def test_every_implementing_phase_is_refused(self) -> None:
        for phase in sorted(IMPLEMENTING_PHASES):
            refusal = plan_missing_refusal(_ticket(), phase=phase)
            assert refusal is not None, f"{phase} must be refused without a plan"
            assert refusal.startswith(PLAN_MISSING_PREFIX)

    def test_refusal_names_both_remedies(self) -> None:
        ticket = _ticket()
        refusal = plan_missing_refusal(ticket, phase="coding")
        assert refusal is not None
        assert f'ticket plan {ticket.pk} "<text>"' in refusal
        assert f"ticket skip-planning {ticket.pk}" in refusal
        assert "--reason" in refusal

    def test_refusal_names_the_subagent_and_the_ticket(self) -> None:
        ticket = _ticket()
        refusal = plan_missing_refusal(ticket, phase="debugging")
        assert refusal is not None
        assert "t3:debugger" in refusal
        assert str(ticket.pk) in refusal

    def test_short_verb_spelling_normalizes_and_is_refused(self) -> None:
        # ``code``/``test`` are accepted spellings a task row can carry; a gate keyed
        # on the gerund alone would let the short verb straight through.
        assert plan_missing_refusal(_ticket(), phase="code") is not None
        assert plan_missing_refusal(_ticket(), phase="  TEST  ") is not None

    def test_a_malformed_skip_marker_is_absent_not_a_skip(self) -> None:
        ticket = _ticket()
        ticket.extra = {"trivial_plan_skip": {"reason": "   ", "by": "operator"}}
        ticket.save()
        assert plan_missing_refusal(ticket, phase="coding") is not None


class TestAllowsWhenADecisionWasRecorded(TestCase):
    def test_a_plan_artifact_satisfies_the_gate(self) -> None:
        ticket = _ticket()
        record_test_plan(ticket, plan_text="Do X by Y", recorded_by="t3:planner")
        assert plan_missing_refusal(ticket, phase="coding") is None

    def test_a_trivial_skip_marker_satisfies_the_gate(self) -> None:
        ticket = _ticket()
        mark_trivial_plan_skip(ticket, reason="one-line constant bump")
        assert plan_missing_refusal(ticket, phase="coding") is None

    def test_the_decision_predicate_reads_both_signals(self) -> None:
        planned, skipped, bare = _ticket(), _ticket(), _ticket()
        record_test_plan(planned, plan_text="Do X by Y", recorded_by="t3:planner")
        mark_trivial_plan_skip(skipped, reason="one-line constant bump")
        assert (has_plan_decision(planned), has_plan_decision(skipped), has_plan_decision(bare)) == (True, True, False)


class TestOnlyAnOwnMergeRequestsFixRoundSkipsThePlan(TestCase):
    def own(self, number: int = 7, *, role: str = Ticket.Role.AUTHOR) -> Ticket:
        url = f"https://gitlab.com/acme/widgets/-/merge_requests/{number}"
        ticket = Ticket.objects.create(issue_url=url, role=role, state=Ticket.State.REVIEW_REQUESTED)
        RedMrFixAttempt.claim(pr_url=url, head_sha="0" * 40, kind=RedMrFixAttempt.Kind.REVIEW_FINDINGS)
        return ticket

    def test_a_debugging_task_that_is_no_fix_round_is_refused_whatever_the_ticket_claimed(self) -> None:
        ticket = self.own()

        with pytest.raises(NoPlanArtifactError):
            ticket.schedule_implementing("debugging", reason="Investigate operational failure (access).")

        session = Session.objects.create(ticket=ticket, agent_id="debugging")
        investigation = Task.objects.create(
            ticket=ticket, session=session, phase="debugging", execution_reason="Investigate operational failure."
        )
        refusal = pre_harness_refusal(investigation, phase="debugging")
        assert refusal is not None
        assert refusal.startswith(PLAN_MISSING_PREFIX)

    def test_the_round_passes_at_mint_and_spawn_and_so_do_the_tasks_continuing_it(self) -> None:
        ticket = self.own()

        round_task = ticket.schedule_implementing("debugging", reason=f"{OWN_MR_FIX_ROUND_MARKER} Fix the threads.")
        round_task.status = Task.Status.COMPLETED
        round_task.save(update_fields=["status"])
        resumed = schedule_resume(round_task, answer="continue")
        (per_repo,) = round_task.spawn_child_tasks(["repo"])

        assert round_task.phase == "debugging"
        for task in (round_task, resumed, per_repo):
            assert plan_missing_refusal(ticket, phase="debugging", task=task) is None

    def test_the_marker_admits_no_other_phase_role_or_quoted_mention(self) -> None:
        author, reviewer = self.own(), self.own(8, role=Ticket.Role.REVIEWER)
        marked = f"{OWN_MR_FIX_ROUND_MARKER} Fix the threads."

        with pytest.raises(NoPlanArtifactError):
            author.schedule_implementing("coding", reason=marked)
        with pytest.raises(NoPlanArtifactError):
            reviewer.schedule_implementing("debugging", reason=marked)
        with pytest.raises(NoPlanArtifactError):
            author.schedule_implementing("debugging", reason=f"Investigate: the log quoted {marked}")


class TestNeverRefusesANonImplementingDispatch(TestCase):
    def test_read_only_and_coordinating_phases_pass_unplanned(self) -> None:
        ticket = _ticket()
        for phase in ("planning", "reviewing", "shipping", "requesting_review", "retro", "e2e_reviewing", "bughunt"):
            assert plan_missing_refusal(ticket, phase=phase) is None, f"{phase} must never be refused"

    def test_an_unknown_phase_passes(self) -> None:
        assert plan_missing_refusal(_ticket(), phase="scanning_news") is None


class TestOriginalBugEndToEndThroughTheOperatorRemedies(TestCase):
    """Reproduce the HOLD end-to-end, then prove the fix.

    Both named remedies drove `ticket.plan()`, whose FSM source is ONLY
    WORK_STARTED — so on the 91/92 surveyed dispatch targets that are NOT in
    WORK_STARTED, the remedy itself raised inside the same atomic() block and
    rolled back, leaving the dispatch refused with no working path forward. The fix records the signal off
    WORK_STARTED too, so the
    SAME dispatch that was refused before now proceeds.
    """

    def test_skip_planning_on_a_non_started_ticket_unblocks_a_refused_dispatch(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        assert plan_missing_refusal(ticket, phase="coding") is not None

        result = cast(
            "dict[str, object]",
            call_command("ticket", "skip-planning", str(ticket.pk), "--reason", "trivial mechanical edit"),
        )
        assert not result.get("error")
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED  # no illegal transition was attempted

        assert plan_missing_refusal(ticket, phase="coding") is None

    def test_plan_on_a_non_started_ticket_unblocks_a_refused_dispatch(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        assert plan_missing_refusal(ticket, phase="debugging") is not None

        result = cast(
            "dict[str, object]",
            call_command(
                "ticket",
                "plan",
                str(ticket.pk),
                "the plan text recorded after the fact",
                "--base-sha",
                _FORTY_HEX,
                "--adequacy-json",
                json.dumps(TEST_ADEQUACY),
            ),
        )
        assert not result.get("error")
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED  # no illegal transition was attempted

        assert plan_missing_refusal(ticket, phase="debugging") is None


LIFECYCLE_PHASES = (
    "scoping",
    "planning",
    "coding",
    "testing",
    "reviewing",
    "shipping",
    "requesting_review",
    "retro",
    "e2e",
    "e2e_reviewing",
    "debugging",
)
OWN_PHASE = {
    LoopAnchorScheme.SCANNING_NEWS: "scanning_news",
    LoopAnchorScheme.BACKLOG_SWEEP: "backlog_sweep",
    LoopAnchorScheme.ARCHITECTURAL_REVIEW: "architectural_review",
}


def _mint(ticket: Ticket, phase: str) -> Task:
    return create_phase_task(ticket, phase=phase, agent_id=phase, reason="x")


class TestALoopsScheduleRowTakesNoLifecycleTask(TestCase):
    def test_the_refused_phases_are_every_lifecycle_phase(self) -> None:
        assert set(LIFECYCLE_PHASES) == CANONICAL_PHASES | IMPLEMENTING_PHASES

    def test_every_lifecycle_phase_is_refused_on_every_registered_anchor_and_writes_no_task(self) -> None:
        for scheme in LoopAnchorScheme:
            anchor = loop_schedule_row(scheme)
            for phase in LIFECYCLE_PHASES:
                with (
                    self.subTest(scheme=scheme, phase=phase),
                    pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "),
                ):
                    _mint(anchor, phase)
            assert not Task.objects.filter(ticket=anchor).exists()

    def test_the_anchors_own_cadence_phase_still_mints(self) -> None:
        for scheme, phase in OWN_PHASE.items():
            with self.subTest(scheme=scheme):
                assert _mint(loop_schedule_row(scheme), phase).phase == phase

    def test_a_ticket_that_is_not_a_schedule_row_still_takes_planning(self) -> None:
        umbrella = Ticket.objects.create(
            overlay="t3-teatree", role=Ticket.Role.AUTHOR, issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#owner-message=97"
        )
        forge = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, issue_url=_FORGE_ISSUE)

        assert [_mint(umbrella, "planning").phase, _mint(forge, "planning").phase] == ["planning", "planning"]

    def test_a_scheduler_refuses_planning_on_an_anchor_and_writes_nothing(self) -> None:
        anchor = loop_schedule_row(LoopAnchorScheme.SCANNING_NEWS)

        with pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "):
            anchor.schedule_planning()

        assert not Task.objects.filter(ticket=anchor).exists()

    def test_a_queued_lifecycle_task_on_an_anchor_is_refused_before_a_turn_is_billed(self) -> None:
        anchor = loop_schedule_row(LoopAnchorScheme.ARCHITECTURAL_REVIEW)
        anchor.state = Ticket.State.PLAN_RECORDED
        anchor.save(update_fields=["state"])
        session = Session.objects.create(ticket=anchor, agent_id="coding")
        task = Task.objects.create(ticket=anchor, session=session, phase="coding")

        refusal = pre_harness_refusal(task, phase="coding")

        assert refusal is not None
        assert refusal.startswith(CADENCE_ANCHOR_REFUSED_PREFIX)

    def test_the_next_step_of_a_plan_recorded_anchor_is_refused_and_writes_nothing(self) -> None:
        anchor = loop_schedule_row(LoopAnchorScheme.WEEKLY_POST)
        anchor.state = Ticket.State.PLAN_RECORDED
        anchor.save(update_fields=["state"])

        with pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "):
            schedule_for_state(anchor)

        assert not Task.objects.filter(ticket=anchor).exists()

    def test_a_child_task_is_refused_on_an_anchor_and_writes_nothing(self) -> None:
        anchor = loop_schedule_row(LoopAnchorScheme.SCANNING_NEWS)
        parent = _mint(anchor, "scanning_news")

        with pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "):
            parent.spawn_child_tasks(["repo"], phase="coding")

        assert not parent.child_tasks.exists()

    def test_a_resume_of_a_lifecycle_task_on_an_anchor_is_refused_and_writes_nothing(self) -> None:
        anchor = loop_schedule_row(LoopAnchorScheme.WEEKLY_POST)
        session = Session.objects.create(ticket=anchor, agent_id="coding")
        parent = Task.objects.create(ticket=anchor, session=session, phase="coding", status=Task.Status.COMPLETED)

        with pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "):
            schedule_resume(parent, answer="continue")

        assert not parent.child_tasks.exists()

    def test_a_card_discussion_on_a_lifecycle_task_of_an_anchor_is_refused_and_writes_nothing(self) -> None:
        anchor = loop_schedule_row(LoopAnchorScheme.ARCHITECTURAL_REVIEW)
        session = Session.objects.create(ticket=anchor, agent_id="coding")
        parent = Task.objects.create(ticket=anchor, session=session, phase="coding", status=Task.Status.COMPLETED)

        with pytest.raises(TaskMintRefusedError, match=r"^cadence_anchor: "):
            schedule_card_discussion(parent, event_id="e1", message="why?")

        assert not parent.child_tasks.exists()


_MESSAGE_ROW = f"{SYNTHETIC_LOOP_UMBRELLA_URL}#owner-message=97"
_BUILD_PHASES = (*sorted(IMPLEMENTING_PHASES), "shipping")


def _message_row() -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, issue_url=_MESSAGE_ROW)


class TestAnUnfiledOwnerMessageRowTakesNoBuildTask(TestCase):
    def test_every_build_phase_is_refused_and_writes_no_task(self) -> None:
        row = _message_row()

        for phase in _BUILD_PHASES:
            with (
                self.subTest(phase=phase),
                pytest.raises(TaskMintRefusedError, match=rf"^{MESSAGE_ROW_REFUSED_PREFIX}"),
            ):
                _mint(row, phase)

        assert not Task.objects.filter(ticket=row).exists()

    def test_the_refusal_says_to_file_the_message_as_a_work_item_first(self) -> None:
        refusal = non_work_item_refusal(_message_row(), phase="coding")

        assert refusal is not None
        assert "File it as a work item first" in refusal

    def test_a_queued_build_task_on_the_row_is_refused_before_a_turn_is_billed(self) -> None:
        row = _message_row()
        session = Session.objects.create(ticket=row, agent_id="coding")
        task = Task.objects.create(ticket=row, session=session, phase="coding")

        refusal = pre_harness_refusal(task, phase="coding")

        assert refusal is not None
        assert refusal.startswith(MESSAGE_ROW_REFUSED_PREFIX)

    def test_a_resume_of_a_build_task_on_the_row_is_refused_and_writes_nothing(self) -> None:
        row = _message_row()
        session = Session.objects.create(ticket=row, agent_id="coding")
        parent = Task.objects.create(ticket=row, session=session, phase="coding", status=Task.Status.COMPLETED)

        with pytest.raises(TaskMintRefusedError, match=rf"^{MESSAGE_ROW_REFUSED_PREFIX}"):
            schedule_resume(parent, answer="continue")

        assert not parent.child_tasks.exists()

    def test_the_row_still_takes_planning_and_the_work_rows_still_take_build_phases(self) -> None:
        forge = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, issue_url=_FORGE_ISSUE)
        directive = Ticket.objects.create(
            overlay="t3-teatree", role=Ticket.Role.AUTHOR, issue_url=f"{DIRECTIVE_IMPL_ANCHOR_PREFIX}7"
        )

        assert non_work_item_refusal(_message_row(), phase="planning") is None
        assert [non_work_item_refusal(row, phase="coding") for row in (forge, directive)] == [None, None]


_STORE_KIND = "test-store"


def _remedy(key: int) -> str:
    return f"confirm reading {key} first"


def _store_row(key: int | str = 7) -> Ticket:
    return Ticket.objects.create(
        overlay="acme", role=Ticket.Role.AUTHOR, issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{_STORE_KIND}={key}"
    )


def _task_on(row: Ticket, phase: str) -> Task:
    return Task.objects.create(ticket=row, session=Session.objects.create(ticket=row, agent_id=phase), phase=phase)


class TestARowsOwnStoreDecidesItsPlan(TestCase):
    def test_the_stores_no_refuses_an_implementing_dispatch_whatever_plan_or_skip_is_recorded(self) -> None:
        row = _store_row()
        record_test_plan(row)
        mark_trivial_plan_skip(row, reason="one-line constant bump")

        with patch.dict(ROW_PLAN_STORES):
            register_row_plans(_STORE_KIND, lambda _key: False, _remedy)

            assert has_plan_decision(row) is False
            assert has_adequate_plan(row) is False
            assert (refusal := plan_missing_refusal(row, phase="debugging")) is not None
            assert refusal.startswith(PLAN_MISSING_PREFIX)
            assert pre_harness_refusal(_task_on(row, "debugging"), phase="debugging") == refusal

    def test_the_stores_no_is_answered_with_the_stores_remedy_not_a_record_a_hand_cannot_make(self) -> None:
        row = _store_row(7)
        record_test_plan(row)
        mark_trivial_plan_skip(row, reason="one-line constant bump")

        with patch.dict(ROW_PLAN_STORES):
            register_row_plans(_STORE_KIND, lambda _key: False, _remedy)

            refusal = plan_missing_refusal(row, phase="debugging") or ""
            with pytest.raises(NoPlanArtifactError) as gate:
                check_plan_artifact(row)

        assert refusal.startswith(PLAN_MISSING_PREFIX)
        for message in (refusal, str(gate.value)):
            assert _remedy(7) in message
            assert "ticket plan" not in message
            assert "ticket skip-planning" not in message

    def test_the_stores_yes_lets_the_dispatch_through_with_nothing_recorded(self) -> None:
        row = _store_row()

        with patch.dict(ROW_PLAN_STORES):
            register_row_plans(_STORE_KIND, lambda _key: True, _remedy)

            assert has_plan_decision(row) is True
            assert has_adequate_plan(row) is True
            assert plan_missing_refusal(row, phase="debugging") is None

    def test_a_store_that_does_not_know_the_row_leaves_the_generic_check_in_force(self) -> None:
        row = _store_row()

        with patch.dict(ROW_PLAN_STORES):
            register_row_plans(_STORE_KIND, lambda _key: None, _remedy)

            assert f'ticket plan {row.pk} "<text>"' in (plan_missing_refusal(row, phase="debugging") or "")
            record_test_plan(row)
            assert plan_missing_refusal(row, phase="debugging") is None

    def test_the_store_is_asked_the_rows_decimal_key_and_nothing_else(self) -> None:
        asked: list[int] = []

        def decided(key: int) -> bool:
            asked.append(key)
            return True

        with patch.dict(ROW_PLAN_STORES):
            register_row_plans(_STORE_KIND, decided, _remedy)
            has_plan_decision(_store_row(41))
            has_plan_decision(_store_row("forty-two"))
            has_plan_decision(Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, issue_url=_FORGE_ISSUE))

        assert asked == [41]

    def test_a_row_of_another_kind_keeps_the_generic_check(self) -> None:
        other = Ticket.objects.create(
            overlay="acme", role=Ticket.Role.AUTHOR, issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#another-kind=7"
        )

        with patch.dict(ROW_PLAN_STORES):
            register_row_plans(_STORE_KIND, lambda _key: True, _remedy)

            assert has_plan_decision(other) is False
