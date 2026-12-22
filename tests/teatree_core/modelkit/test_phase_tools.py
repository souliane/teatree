import pytest

from teatree.agents.result_schema import PHASE_REQUIRED_EVIDENCE
from teatree.core.modelkit.phase_tools import (
    ALL_TOOLS,
    ENVELOPE_VERDICT_PHASES,
    MCP_WRITE,
    VERDICT_REVIEW_PHASES,
    disallowed_tools_for_phase,
    mcp_write_tool_granted,
    mcp_write_tools_for_phase,
    phase_writes_checkout,
    tools_for_phase,
)
from teatree.core.modelkit.phases import IMPLEMENTING_PHASES, KNOWN_PHASES, SUBAGENT_BY_PHASE

MCP_WRITE_PHASES = frozenset({"coding", "testing", "e2e", "debugging", "shipping", "architectural_review"})
PEER_MAILBOX_TOOLS = frozenset({"agent_mailbox_send", "agent_mailbox_inbox", "agent_mailbox_wait"})
SHELL_PHASES = frozenset(
    {
        "planning",
        "reviewing",
        "e2e_reviewing",
        "bughunt",
        "coordinating",
        "dogfood_smoke",
        "docs_refresh",
        "backlog_sweep",
        "restating",
    }
)
#: A coordinating run's MCP writes are decided by who asked, in teatree.agents.coordinator_capabilities.
MAILBOX_PHASES = (SHELL_PHASES | {"critic_reviewing"}) - {"coordinating"}


class TestPeerMailboxGrant:
    def test_every_phase_with_the_shell_and_no_mcp_write_holds_the_mailbox_grant(self) -> None:
        derived = {
            phase
            for phase in KNOWN_PHASES
            if "shell" in tools_for_phase(phase) and MCP_WRITE not in tools_for_phase(phase)
        }
        assert derived == SHELL_PHASES
        for phase in derived - {"coordinating"}:
            assert mcp_write_tools_for_phase(phase) >= PEER_MAILBOX_TOOLS
            assert MCP_WRITE not in tools_for_phase(phase)

    def test_exactly_the_shell_phases_and_the_critic_hold_the_mailbox_grant(self) -> None:
        holders = {phase for phase in KNOWN_PHASES if "agent_mailbox_send" in mcp_write_tools_for_phase(phase)}
        assert holders == MAILBOX_PHASES
        assert mcp_write_tools_for_phase("plan") >= PEER_MAILBOX_TOOLS
        assert mcp_write_tools_for_phase("review") >= PEER_MAILBOX_TOOLS
        assert mcp_write_tools_for_phase("requesting_review") == frozenset({"review_request_post"})
        others = KNOWN_PHASES - MAILBOX_PHASES - {"requesting_review"}
        assert all(not mcp_write_tools_for_phase(phase) for phase in others)


class TestEscalateGrant:
    def test_the_mailbox_phases_hold_escalate_and_the_mailbox_and_nothing_else(self) -> None:
        for phase in MAILBOX_PHASES:
            assert mcp_write_tools_for_phase(phase) == PEER_MAILBOX_TOOLS | {"escalate"}
        assert {phase for phase in KNOWN_PHASES if "escalate" in mcp_write_tools_for_phase(phase)} == MAILBOX_PHASES

    def test_a_phase_reaches_escalate_exactly_when_named_or_holding_the_mcp_write_grant(self) -> None:
        reaching = {phase for phase in KNOWN_PHASES if mcp_write_tool_granted(phase, "escalate")}
        assert reaching == MAILBOX_PHASES | MCP_WRITE_PHASES

    def test_every_phase_with_the_shell_may_escalate(self) -> None:
        shelled = {phase for phase in KNOWN_PHASES if "shell" in tools_for_phase(phase)} - {"coordinating"}
        assert all(mcp_write_tool_granted(phase, "escalate") for phase in shelled)

    def test_a_bughunt_task_may_escalate(self) -> None:
        assert mcp_write_tool_granted("bughunt", "escalate")

    def test_the_answering_phase_never_reaches_escalate(self) -> None:
        assert "escalate" not in mcp_write_tools_for_phase("answering")
        assert MCP_WRITE not in tools_for_phase("answering")
        assert not mcp_write_tool_granted("answering", "escalate")


class TestTheCoordinatorsWrites:
    def test_the_phase_table_grants_the_coordinating_phase_no_write_of_its_own(self) -> None:
        assert mcp_write_tools_for_phase("coordinating") == frozenset()

    def test_no_forge_issue_write_is_granted_to_it(self) -> None:
        assert not {"gitlab_issue_note", "gitlab_issue_create"} & mcp_write_tools_for_phase("coordinating")

    def test_the_colleague_review_tools_are_never_granted_to_it(self) -> None:
        assert not {"review_post_comment", "review_post_comments", "review_request_post"} & mcp_write_tools_for_phase(
            "coordinating"
        )


class TestReviewPhaseSets:
    def test_the_recorded_verdict_phases_are_the_two_review_phases(self) -> None:
        assert {"reviewing", "e2e_reviewing"} == VERDICT_REVIEW_PHASES

    def test_the_merge_clearing_envelope_belongs_to_the_reviewing_phase_alone(self) -> None:
        assert {"reviewing"} == ENVELOPE_VERDICT_PHASES


class TestMcpWriteGrant:
    def test_only_the_authoring_and_shipping_phases_may_write_through_mcp(self) -> None:
        assert {phase for phase in KNOWN_PHASES if MCP_WRITE in tools_for_phase(phase)} == MCP_WRITE_PHASES


class TestToolsForPhase:
    def test_write_phase_gets_shell_and_write(self) -> None:
        coding = tools_for_phase("coding")
        assert {"shell", "write_file", "edit_file", "read_file"} <= coding

    def test_review_phase_has_shell_and_read_but_never_write(self) -> None:
        # F4: the reviewer skill requires the shell (cold-review checkout,
        # `t3 tool verify-gates`, `git log -S`, `t3 review post-comment`) to
        # produce a merge_safe/hold verdict — but never mutates source, so it
        # keeps the read-mostly-with-shell shape (no write/edit).
        reviewing = tools_for_phase("reviewing")
        assert {"read_file", "search_files", "shell"} <= reviewing
        assert "write_file" not in reviewing
        assert "edit_file" not in reviewing

    def test_short_verb_spelling_resolves_same_as_gerund(self) -> None:
        assert tools_for_phase("review") == tools_for_phase("reviewing")
        assert tools_for_phase("code") == tools_for_phase("coding")

    def test_unknown_phase_falls_back_to_review_with_a_shell_never_full(self) -> None:
        unknown = tools_for_phase("no-such-phase")
        assert "shell" in unknown
        assert "edit_file" not in unknown
        assert "write_file" not in unknown
        assert "read_file" in unknown

    def test_disallowed_is_the_exact_complement(self) -> None:
        for phase in ("coding", "reviewing", "planning", "shipping"):
            allowed = tools_for_phase(phase)
            disallowed = disallowed_tools_for_phase(phase)
            assert allowed | disallowed == ALL_TOOLS
            assert allowed & disallowed == frozenset()

    def test_review_phase_disallows_write_but_allows_shell(self) -> None:
        disallowed = disallowed_tools_for_phase("reviewing")
        assert {"write_file", "edit_file"} <= disallowed
        assert "shell" not in disallowed


class TestDispatchablePhaseTotality:
    """Every dispatchable phase resolves an explicit, correct tool set."""

    def test_bughunt_executes_but_never_writes(self) -> None:
        bughunt = tools_for_phase("bughunt")
        assert {"shell", "dispatch_subtask", "read_file", "search_files"} <= bughunt
        assert "write_file" not in bughunt
        assert "edit_file" not in bughunt

    def test_debugging_gets_the_full_write_set(self) -> None:
        debugging = tools_for_phase("debugging")
        assert {"shell", "write_file", "edit_file", "read_file"} <= debugging

    @pytest.mark.parametrize("phase", sorted(VERDICT_REVIEW_PHASES))
    def test_every_verdict_review_phase_gets_the_shell_never_write(self, phase: str) -> None:
        # Each verdict-review phase's deliverable is a RECORDED verdict. The MCP
        # post path is GitLab-only, so on a GitHub PR the shell (`t3 <overlay> review
        # record` / `t3 review post-comment`, bound to a `git rev-parse
        # HEAD` sha off a `git worktree add --detach` cold checkout) is how a
        # reviewer posts findings — a shell-less member stalls and leaks an
        # "I have no Bash/git/gh" question to the owner. It still never mutates source.
        tools = tools_for_phase(phase)
        assert {"read_file", "search_files", "shell"} <= tools, phase
        assert "write_file" not in tools, phase
        assert "edit_file" not in tools, phase

    def test_the_schema_requires_a_returned_verdict_on_exactly_the_envelope_phases(self) -> None:
        required = {phase for phase, evidence in PHASE_REQUIRED_EVIDENCE.items() if "review_verdict" in evidence}
        assert required == ENVELOPE_VERDICT_PHASES

    def test_the_shell_recorded_e2e_lane_is_the_only_recorded_phase_the_schema_does_not_require(self) -> None:
        assert {"e2e_reviewing"} == VERDICT_REVIEW_PHASES - ENVELOPE_VERDICT_PHASES

    def test_verdict_review_phases_membership_is_exactly_the_two(self) -> None:
        # Pin the exact membership: the set drives the `dict.fromkeys` shell grant
        # in the table, so adding e.g. `scoping` here would silently hand it the
        # shell. This closes that gap — a membership change must update this test.
        assert frozenset({"reviewing", "e2e_reviewing"}) == VERDICT_REVIEW_PHASES

    def test_requesting_review_stays_read_only(self) -> None:
        # Anti-over-correction control: `requesting_review` posts no verdict, so it
        # is NOT in the verdict set and keeps the plain read-only grant.
        assert "shell" not in tools_for_phase("requesting_review")

    def test_architectural_review_can_implement_and_commit_its_findings(self) -> None:
        # The periodic architectural-review pass ends in a pushed PR, not a report,
        # so it needs write/edit on top of the read+shell a review walk takes. It is
        # NOT a VERDICT_REVIEW_PHASES member: those record a verdict on someone
        # else's diff, this one authors its own.
        tools = tools_for_phase("architectural_review")
        assert {"read_file", "search_files", "shell", "write_file", "edit_file"} <= tools

    def test_architectural_review_cannot_spawn_sub_agents(self) -> None:
        # Anti-over-correction control: the skill implements its batch serially on
        # one branch, and a cadence-fired phase fanning out would multiply unattended
        # agents past the admission governor, which does not meter the sub-agent path.
        assert "dispatch_subtask" not in tools_for_phase("architectural_review")
        assert "dispatch_subtask" in disallowed_tools_for_phase("architectural_review")


class TestTheCoordinatorsPhaseStaysReadOnly:
    """The coordinator reads untrusted thread text, so proposing actions never widened its tools."""

    def test_answering_reads_searches_recalls_and_browses_and_nothing_else(self) -> None:
        assert tools_for_phase("answering") == {
            "read_file",
            "recall_memory",
            "search_files",
            "web_fetch",
            "web_search",
        }
        assert disallowed_tools_for_phase("answering") == {
            "dispatch_subtask",
            "edit_file",
            MCP_WRITE,
            "record_attempt",
            "shell",
            "write_file",
        }
        assert mcp_write_tools_for_phase("answering") == frozenset()


class TestTheRestatingPhaseReadsAndNeverWrites:
    def test_it_is_dispatched_to_the_planner_and_is_not_an_implementing_phase(self) -> None:
        assert SUBAGENT_BY_PHASE["author", "restating"] == "t3:planner"
        assert "restating" not in IMPLEMENTING_PHASES

    def test_its_tool_table_denies_every_write_and_the_fan_out(self) -> None:
        denied = {"write_file", "edit_file", "dispatch_subtask", MCP_WRITE}

        assert not tools_for_phase("restating") & denied
        assert denied <= disallowed_tools_for_phase("restating")
        assert not phase_writes_checkout("restating")

    def test_it_keeps_the_shell_the_restate_command_runs_through(self) -> None:
        assert {"read_file", "search_files", "shell"} <= tools_for_phase("restating")
