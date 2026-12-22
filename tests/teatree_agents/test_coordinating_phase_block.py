"""The coordinator's brief and agent definition say what its run is served: steer, pause and resume, never merge."""

from pathlib import Path

from django.test import TestCase

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinating_phase_block import coordinating_phase_lines
from teatree.agents.coordinator_audience import AUDIENCE_RULE, audience_lines
from teatree.agents.coordinator_capabilities import DANGEROUS_TOOLS, HELD_DANGERS, admin_exceptions_line
from teatree.agents.coordinator_classify import classify_admin_call
from teatree.agents.live_coordinator_controls import STEERABLE_TARGET_PHASES
from teatree.core.models import Session, Task
from tests.factories import TicketFactory

_AGENT_DEFINITION = Path(__file__).resolve().parents[2] / "agents" / "coordinator.md"


def _coordinating_task(origin: dict[str, str] | None = None) -> Task:
    ticket = TicketFactory(overlay="t3-teatree")
    session = Session.objects.create(ticket=ticket, agent_id="coordinating")
    return Task.objects.create(
        ticket=ticket,
        session=session,
        phase="coordinating",
        status=Task.Status.CLAIMED,
        slack_origin={"asker_level": "admin"} if origin is None else origin,
    )


_REFUSAL_CLAIMS = ("not served", "has no tool", "is refused to you", "cannot merge", "cannot deploy")


class TestTheServedVerbsAreNamed(TestCase):
    def test_the_brief_names_steer_follow_up_pause_and_resume(self) -> None:
        brief = "\n".join(coordinating_phase_lines(_coordinating_task()))

        for verb in ("live steer", "live follow-up", "live pause", "live resume"):
            assert verb in brief, verb
        assert "coordinating task" in brief

    def test_the_agent_definition_names_the_reads_and_controls(self) -> None:
        text = _AGENT_DEFINITION.read_text(encoding="utf-8")

        for verb in ("live steer", "live follow-up", "live pause", "live resume", "db query"):
            assert verb in text, verb


class TestTheAdminsExceptionsHaveOneSource(TestCase):
    def test_the_admin_brief_states_every_danger_the_code_raises_a_card_for(self) -> None:
        brief = "\n".join(coordinating_phase_lines(_coordinating_task()))

        assert admin_exceptions_line() in brief
        for danger in (*DANGEROUS_TOOLS.values(), *HELD_DANGERS):
            assert danger.action in brief, danger.action
        assert "merging and deploying included" in brief

    def test_neither_the_brief_nor_the_agent_definition_claims_a_call_is_not_served(self) -> None:
        brief = "\n".join(coordinating_phase_lines(_coordinating_task())).casefold()
        definition = _AGENT_DEFINITION.read_text(encoding="utf-8").casefold()

        for claim in _REFUSAL_CLAIMS:
            assert claim not in brief, claim
            assert claim not in definition, claim

    def test_merging_and_deploying_are_served_by_the_admins_own_classifier(self) -> None:
        for name, call in (
            ("mcp__teatree__pr_merge", {}),
            ("Bash", {"command": "glab job play 123"}),
            ("Bash", {"command": "glab ci run --branch main"}),
        ):
            assert classify_admin_call(name, call, CLAUDE_VOCABULARY) is None, (name, call)

    def test_the_agent_definition_lists_no_exception_of_its_own(self) -> None:
        definition = _AGENT_DEFINITION.read_text(encoding="utf-8")

        for danger in (*DANGEROUS_TOOLS.values(), *HELD_DANGERS):
            assert danger.action not in definition, danger.action

    def test_the_brief_and_the_definition_name_every_phase_the_run_may_steer(self) -> None:
        brief = "\n".join(coordinating_phase_lines(_coordinating_task()))
        text = _AGENT_DEFINITION.read_text(encoding="utf-8")

        for phase in STEERABLE_TARGET_PHASES:
            assert phase in brief, phase
            assert phase in text, phase


class TestTheBriefNamesItsAudience(TestCase):
    def test_a_direct_message_turn_says_only_its_writer_reads_the_reply(self) -> None:
        brief = coordinating_phase_lines(
            _coordinating_task({"asker_level": "admin", "channel": "D1", "slack_ts": "1.0"})
        )

        assert audience_lines("D1")[0] in brief
        assert AUDIENCE_RULE in brief

    def test_a_shared_channel_turn_names_the_channel_as_its_audience(self) -> None:
        brief = coordinating_phase_lines(
            _coordinating_task({"asker_level": "colleague", "channel": "C9", "slack_ts": "1.0"})
        )

        assert (
            "AUDIENCE. Your reply goes to the shared channel C9: everyone who can read that channel reads it." in brief
        )
        assert AUDIENCE_RULE in brief

    def test_a_turn_that_answers_no_message_states_no_audience(self) -> None:
        assert not [line for line in coordinating_phase_lines(_coordinating_task()) if line.startswith("AUDIENCE.")]


class TestTheBriefNamesWhoIsAsking(TestCase):
    def test_an_admin_turn_names_the_admin_level_and_no_read_only_rule(self) -> None:
        task = _coordinating_task()
        task.merge_slack_origin(asker_level="admin")

        brief = "\n".join(coordinating_phase_lines(task))

        assert "Asker level: admin" in brief
        assert "read and answer only" not in brief

    def test_a_turn_with_no_recorded_level_gets_the_read_only_brief_and_says_so(self) -> None:
        brief = "\n".join(coordinating_phase_lines(_coordinating_task(origin={})))

        assert "Asker level: not recorded, so this run is read-only" in brief
        assert "Otherwise read and answer only" in brief
        assert "the shared ownership gate checks" in brief
        assert "admin's coordinator" not in brief

    def test_a_colleague_turn_names_the_level_and_forbids_control_verbs(self) -> None:
        task = _coordinating_task()
        task.merge_slack_origin(asker_level="colleague")

        brief = "\n".join(coordinating_phase_lines(task))

        assert "Asker level: colleague" in brief
        assert "read and answer only" in brief
        assert "Run no `live` control verb" in brief


class TestWhatEachBriefServes(TestCase):
    def test_an_admin_brief_says_everything_is_served_and_an_order_is_carried_out_or_queued(self) -> None:
        task = _coordinating_task()
        task.merge_slack_origin(asker_level="admin")

        brief = "\n".join(coordinating_phase_lines(task))

        served_words = (
            "every tool of the teatree MCP server",
            "pr_merge",
            "ticket_start",
            "ticket_add_repos",
            "question_reopen",
            "question_dismiss",
            "tasks create",
            "one of their exceptions",
            "never answer",
        )
        for served in served_words:
            assert served in brief, served

    def test_a_colleague_brief_carries_no_admin_context_and_says_how_work_is_requested(self) -> None:
        task = _coordinating_task()
        task.merge_slack_origin(asker_level="colleague")

        brief = "\n".join(coordinating_phase_lines(task))

        assert "coworker" in brief
        assert "request_work" in brief
        admin_only_words = (
            "HOLD THE LINE",
            "OWNER'S TIME",
            "admin's coordinator",
            "Standing rules",
            "pr_merge",
            "ticket_start",
            "ticket_add_repos",
            "question_reopen",
            "question_dismiss",
        )
        for admin_only in admin_only_words:
            assert admin_only not in brief, admin_only
