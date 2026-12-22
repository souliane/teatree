"""Every `t3` command has one route from an agent slot: its own process, the worker, an MCP tool, or nowhere."""

import re
from pathlib import Path

import pytest
import typer.main
from django.core.management import load_command_class

import teatree.cli
from teatree.agent_sandbox.on_behalf_argv import VERBS
from teatree.agent_sandbox.t3_routes import (
    ADMIN_ASKER,
    ROUTES_FILE,
    Bound,
    Route,
    Via,
    arguments_after,
    classify,
    listed_overlays,
    load_table,
)
from teatree.config.settings import OverlayEntry
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE
from teatree.mcp import command_catalogue
from teatree.ops.management.commands import asks
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.session_guard.command_inventory import CLI_ROWS

OVERLAY = OverlayEntry.canonical_overlay_name(FACTORY_OVERLAY)
SKILLS = Path(__file__).resolve().parents[2] / "skills"
QUOTED_COMMAND = re.compile(r"`t3 ([a-z][a-z0-9_-]*(?: [a-z][a-z0-9_-]*){0,3})")


@pytest.fixture(autouse=True)
def isolated_cli_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(teatree.cli.app, "registered_groups", list(teatree.cli.app.registered_groups))


def _words(catalogue_path: str) -> list[str]:
    return catalogue_path.split()[1:]


def _quoted_by_the_skills() -> set[str]:
    documents = sorted(SKILLS.rglob("*.md"))
    return {found[1] for document in documents for found in QUOTED_COMMAND.finditer(document.read_text("utf-8"))}


def _without_overlay(words: list[str]) -> list[str]:
    return words[1:] if words[0] in listed_overlays() else words


def _is_a_verb_of_an_overlay_tool(command: str) -> bool:
    """The catalogue lists an overlay tool as one group; its verbs are the subcommands of its management command."""
    *group, verb = command.split()
    if len(group) != 2 or group[0] != "tool":
        return False
    tool = load_command_class("teatree.ops", group[1].replace("-", "_"))
    return verb in typer.main.get_command(tool.typer_app).commands


def _is_classified_or_a_group_of_commands_that_are(text: str, leaves: list[list[str]]) -> bool:
    words = _without_overlay(text.split())
    return classify(words).listed or any(leaf[: len(words)] == words for leaf in leaves)


class TestClassifying:
    @pytest.mark.parametrize(
        ("argv", "via"),
        [
            (["tool", "verify-gates"], Via.LOCAL),
            (["run", "tests"], Via.LOCAL),
            ([OVERLAY, "run", "tests", "path/to/test.py"], Via.LOCAL),
            ([OVERLAY, "lifecycle", "visit-phase", "7", "coding"], Via.BRIDGED),
            ([OVERLAY, "tasks", "complete", "3"], Via.BRIDGED),
            ([OVERLAY, "notify", "send", "progress"], Via.BRIDGED),
            ([OVERLAY, "logs", "search", "--text", "Governor DENIED"], Via.BRIDGED),
            ([OVERLAY, "ticket", "transition", "7", "coding"], Via.BRIDGED),
            ([OVERLAY, "pr", "create", "7"], Via.MCP),
            (["review", "post-comment", "org/proj", "3"], Via.MCP),
            ([OVERLAY, "factory_secrets", "get", "gitlab/pat"], Via.REFUSED),
            ([OVERLAY, "factory_secrets", "plug", "claude", "max", "--handle", "amy"], Via.REFUSED),
            ([OVERLAY, "ticket", "merge", "7"], Via.LOCAL),
            ([OVERLAY, "gate", "answer-first", "disable"], Via.LOCAL),
            (["worker", "stop"], Via.LOCAL),
            (["mcp", "serve"], Via.REFUSED),
            ([OVERLAY, "db", "shell"], Via.REFUSED),
            ([OVERLAY, "config_setting", "set", "x", "1"], Via.REFUSED),
        ],
    )
    def test_a_command_takes_the_route_its_group_and_leaf_say(self, argv: list[str], via: Via) -> None:
        assert classify(argv).via is via

    def test_the_longest_listed_path_wins_over_its_group(self) -> None:
        assert classify([OVERLAY, "slack", "check"]).via is Via.BRIDGED
        assert classify([OVERLAY, "slack", "other"]).via is Via.LOCAL

    def test_a_command_nobody_listed_runs_in_the_slot(self) -> None:
        route = classify([OVERLAY, "no-such-group", "no-such-leaf"])

        assert route == Route(Via.LOCAL, listed=False, hint="")

    def test_an_mcp_route_names_the_tool_to_use_instead(self) -> None:
        assert "mcp__teatree__pr_create" in classify([OVERLAY, "pr", "create", "7"]).hint

    def test_the_overlay_name_and_the_placeholder_are_not_part_of_the_command(self) -> None:
        assert classify(["<overlay>", "tasks", "list"]) == classify(["tasks", "list"])
        assert classify([OVERLAY, "tasks", "list"]) == classify(["tasks", "list"])

    def test_no_arguments_runs_in_the_slot(self) -> None:
        assert classify([]).via is Via.LOCAL

    def test_the_factorys_own_overlay_is_one_the_table_strips(self) -> None:
        assert OVERLAY in listed_overlays()

    def test_only_architectural_review_runs_are_served_review_publication(self) -> None:
        route = classify([OVERLAY, "pr", "publish-review"])

        assert route.via is Via.BRIDGED
        assert route.phase == ARCHITECTURAL_REVIEW_PHASE


EXECUTES_THE_CHECKOUT = [
    ["worktree", "provision"],
    ["worktree", "start"],
    ["worktree", "smoke-test"],
    ["workspace", "provision"],
    ["workspace", "start"],
    ["db", "refresh"],
    ["db", "restore-ci"],
    ["db", "reset-passwords"],
    ["e2e", "run"],
    ["e2e", "in-tree"],
    ["e2e", "project"],
    ["e2e", "external"],
]
STILL_BRIDGED = [
    ["worktree", "status"],
    ["worktree", "ready"],
    ["worktree", "diagnose"],
    ["worktree", "teardown"],
    ["workspace", "emit"],
    ["workspace", "ready"],
    ["workspace", "landscape"],
    ["e2e", "lanes"],
    ["e2e", "trigger-ci"],
    ["live", "list"],
    ["live", "inspect"],
    ["notion", "fetch"],
    ["asks", "evidence"],
]
NOT_THE_RUNS_TO_DECIDE = [
    ["ticket", "e2e-bypass"],
    ["ticket", "plan-bypass"],
    ["ticket", "rubric-waive"],
    ["ticket", "dod-override"],
    ["notion", "setup"],
    ["slack", "read"],
    ["forge_writer"],
    ["started_tickets"],
    ["scorecard"],
    ["smoke"],
    ["intake_skipped"],
    ["pr", "ensure-remote-pr"],
]


class TestOpeningAPrForAForgeOnlyBranch:
    """The worker would open a PR on any project the caller names, past the gated create a slot is sent to."""

    @pytest.mark.parametrize(
        "argv",
        [
            [OVERLAY, "pr", "ensure-remote-pr", "--project", "org/repo", "--branch", "b", "--title", "t"],
            [OVERLAY, "pr", "--", "ensure-remote-pr", "--project", "org/repo"],
        ],
        ids=" ".join,
    )
    def test_a_slot_is_refused_and_sent_to_the_gated_create(self, argv: list[str]) -> None:
        route = classify(argv)

        assert route.via is Via.LOCAL
        assert route.listed
        assert "mcp__teatree__pr_create" in route.hint

    def test_no_verb_of_a_slot_opens_a_pull_request_past_the_ship_gates(self) -> None:
        assert classify([OVERLAY, "pr", "create", "7"]).via is Via.MCP
        assert classify([OVERLAY, "pr", "ensure-pr", "--repo", "/repo"]).via is Via.LOCAL
        assert classify([OVERLAY, "pr", "fetch-issue", "7"]).via is Via.BRIDGED


class TestWhatMakesTheWorkerRunAChecksOwnScripts:
    @pytest.mark.parametrize("words", EXECUTES_THE_CHECKOUT, ids=" ".join)
    def test_a_command_that_installs_builds_migrates_or_runs_a_checkouts_scripts_runs_in_the_slot_not_the_worker(
        self, words: list[str]
    ) -> None:
        route = classify([OVERLAY, *words])

        assert route.via is Via.LOCAL
        assert route.listed
        assert route.hint, "the bridge names what the agent does instead when it is asked to run one"

    @pytest.mark.parametrize("words", STILL_BRIDGED, ids=" ".join)
    def test_a_command_that_runs_none_of_it_in_the_worker_stays_bridged(self, words: list[str]) -> None:
        assert classify([OVERLAY, *words]).via is Via.BRIDGED

    def test_the_slots_own_end_to_end_run_is_the_one_the_refusal_points_to(self) -> None:
        assert "t3 teatree run e2e" in classify([OVERLAY, "e2e", "run"]).hint
        assert classify([OVERLAY, "run", "e2e", "e2e/spec.ts"]).via is Via.LOCAL


class TestWhatOnlyTheOwnerOrTheWorkerMayDo:
    @pytest.mark.parametrize("words", NOT_THE_RUNS_TO_DECIDE, ids=" ".join)
    def test_a_waiver_a_gate_override_a_steer_or_a_secret_store_write_is_never_bridged_for_a_slot(
        self, words: list[str]
    ) -> None:
        route = classify([OVERLAY, *words])

        assert route.via in {Via.LOCAL, Via.REFUSED}
        assert route.listed
        assert route.hint, "the bridge names what the agent does instead"

    def test_no_command_that_claims_a_human_authorized_waiver_or_a_clear_without_review_is_served(self) -> None:
        claims = re.compile(r"HUMAN[- ]authori[sz]ed|no re-review|\bbypass\b|\bwaive[rs]?\b", re.IGNORECASE)
        records = command_catalogue.build_command_catalogue()
        served = [
            record.path
            for record in records
            if claims.search(record.summary) and classify(_words(record.path)).via is Via.BRIDGED
        ]

        assert any(claims.search(record.summary) for record in records), (
            "no command makes the claim, so this reads none"
        )
        assert not served, f"these override a gate and are not the run's to make: {served}"


ASKS_VERBS_SERVED_TO_A_SLOT = [
    "status",
    "list",
    "show",
    "evidence",
    "propose",
    "restate",
    "need",
    "link",
    "verify",
    "raise",
]
ASKS_VERBS_SERVED_TO_THE_FILING_WORKER = ["file"]
ASKS_VERBS_KEPT_OFF_THE_SANDBOX_ROUTE = [
    "add",
    "ack",
    "withdraw",
    "flag",
    "wait",
    "import",
    "tick",
    "flush",
]


class TestTheSandboxRouteForToolAsksIsRestrictedToTheReadAndProposeVerbs:
    @pytest.mark.parametrize("verb", ASKS_VERBS_SERVED_TO_A_SLOT)
    def test_a_read_or_propose_verb_is_served_to_a_slot(self, verb: str) -> None:
        route = classify([OVERLAY, "asks", verb])

        assert route.via is Via.BRIDGED
        assert route.listed

    @pytest.mark.parametrize("verb", ASKS_VERBS_KEPT_OFF_THE_SANDBOX_ROUTE)
    def test_the_other_verbs_are_not_on_the_sandbox_route(self, verb: str) -> None:
        route = classify([OVERLAY, "asks", verb, "synthetic words"])

        assert route.via is Via.LOCAL
        assert route.listed
        assert route.hint

    def test_every_verb_of_the_command_is_in_one_of_the_three_lists(self) -> None:
        verbs = {command.name or command.callback.__name__ for command in asks.Command.typer_app.registered_commands}

        assert verbs == {
            *ASKS_VERBS_SERVED_TO_A_SLOT,
            *ASKS_VERBS_SERVED_TO_THE_FILING_WORKER,
            *ASKS_VERBS_KEPT_OFF_THE_SANDBOX_ROUTE,
        }


REVIEW_VERBS_SERVED_TO_A_SLOT = [
    "apply-reviewer-policy",
    "checkout",
    "delete-draft-note",
    "delete-discussion",
    "delete-issue-note",
    "findings",
    "list-draft-notes",
    "lock-acquire",
    "lock-status",
    "merge-tree",
    "publish-draft-notes",
    "publish-findings",
    "record-evidence",
    "reply-to-discussion",
    "resolve-discussion",
    "status",
    "update-note",
]
#: The writes on a merge request a slot is served and a verdict-review run never is.
WRITES_REFUSED_TO_A_VERDICT_REVIEW_RUN = [
    "pr post-test-plan",
    "review apply-reviewer-policy",
    "review delete-discussion",
    "review delete-draft-note",
    "review delete-issue-note",
    "review publish-draft-notes",
    "review publish-findings",
    "review reply-to-discussion",
    "review resolve-discussion",
    "review update-note",
]
REVIEW_VERBS_KEPT_OFF_THE_SANDBOX_ROUTE = [
    "approve-live-post",
    "approve-on-behalf",
    "hand-merge",
    "post-comment",
    "record",
    "run",
    "unapprove",
]


def _review_verbs() -> set[str]:
    words = (_without_overlay(_words(record.path)) for record in command_catalogue.build_command_catalogue())
    return {leaf[1] for leaf in words if len(leaf) > 1 and leaf[0] == "review"}


class TestOnlyAReviewingOrCriticTaskRecordsAReviewVerdict:
    @pytest.mark.parametrize(
        "words",
        [
            ["review", "record", "42", "org/repo", "--verdict", "merge_safe"],
            ["ticket", "rubric-grade", "42", "--grader-identity", "cold-reviewer-1"],
        ],
        ids=lambda words: " ".join(words[:2]),
    )
    def test_a_slot_records_neither_a_review_verdict_nor_a_rubric_grade(self, words: list[str]) -> None:
        route = classify([OVERLAY, *words])

        assert route.via is Via.LOCAL
        assert route.listed
        assert route.bound is None
        assert "only a reviewing or critic task records" in route.hint

    @pytest.mark.parametrize(
        "argv",
        [
            [OVERLAY, "review", "--", "record", "42", "org/repo", "--verdict", "merge_safe"],
            [OVERLAY, "ticket", "--", "rubric-grade", "42", "--grader-identity", "cold-reviewer-1"],
            ["--", OVERLAY, "--", "review", "--", "record", "42", "org/repo"],
            ["review", "--", "record", "42", "org/repo"],
        ],
        ids=" ".join,
    )
    def test_a_separator_before_the_verb_reaches_the_same_refusal(self, argv: list[str]) -> None:
        # Each Click group consumes one `--` before its subcommand, so the CLI runs the verb the separator hides.
        route = classify(argv)

        assert route.via is Via.LOCAL
        assert "only a reviewing or critic task records" in route.hint

    def test_the_other_commands_of_the_ticket_group_stay_bound_to_the_runs_own_ticket(self) -> None:
        assert classify([OVERLAY, "ticket", "rubric-set", "42"]).bound is Bound.TICKET
        assert classify([OVERLAY, "ticket", "plan", "42"]).bound is Bound.TICKET

    @pytest.mark.parametrize("verb", REVIEW_VERBS_SERVED_TO_A_SLOT)
    def test_a_review_verb_that_records_no_verdict_is_served_to_a_slot(self, verb: str) -> None:
        assert classify([OVERLAY, "review", verb]).via is Via.BRIDGED

    @pytest.mark.parametrize("command", WRITES_REFUSED_TO_A_VERDICT_REVIEW_RUN)
    def test_a_write_is_served_to_a_slot_but_never_to_a_verdict_review_run(self, command: str) -> None:
        route = classify([OVERLAY, *command.split(), "synthetic words"])

        assert (route.via, route.refused_phases) == (Via.BRIDGED, VERDICT_REVIEW_PHASES)

    @pytest.mark.parametrize("command", sorted(path for path, row in CLI_ROWS.items() if row.action is not None))
    def test_every_write_the_session_guard_gates_is_refused_to_a_verdict_review_run(self, command: str) -> None:
        assert classify(command.split()).refused_phases == VERDICT_REVIEW_PHASES

    def test_the_publish_a_push_is_served_as_is_refused_to_a_verdict_review_run(self) -> None:
        route = classify([OVERLAY, "started_tickets", "publish", "42"])

        assert (route.via, route.bound, route.refused_phases) == (Via.BRIDGED, Bound.TICKET, VERDICT_REVIEW_PHASES)

    def test_fetching_refs_into_the_runs_own_checkouts_stays_served_to_a_verdict_review_run(self) -> None:
        assert classify([OVERLAY, "started_tickets", "fetch-refs", "42", "main"]).refused_phases == frozenset()

    @pytest.mark.parametrize("verb", ["findings", "checkout", "merge-tree", "status"])
    def test_a_review_read_stays_served_to_a_verdict_review_run(self, verb: str) -> None:
        assert classify([OVERLAY, "review", verb]).refused_phases == frozenset()

    def test_the_route_table_holds_no_hand_written_list_of_the_refused_writes(self) -> None:
        assert "refused_phases" not in ROUTES_FILE.read_text(encoding="utf-8")

    @pytest.mark.parametrize("verb", REVIEW_VERBS_KEPT_OFF_THE_SANDBOX_ROUTE)
    def test_the_other_review_verbs_are_not_served_to_a_slot(self, verb: str) -> None:
        route = classify([OVERLAY, "review", verb, "synthetic words"])

        assert route.via in {Via.LOCAL, Via.MCP}
        assert route.listed

    def test_every_review_verb_of_the_cli_is_in_one_of_the_two_lists(self) -> None:
        listed = {*REVIEW_VERBS_SERVED_TO_A_SLOT, *REVIEW_VERBS_KEPT_OFF_THE_SANDBOX_ROUTE, "approve", "authorize"}

        assert _review_verbs() == listed


class TestWhatAnAdminsCoordinatingRunDoesOnHisBehalf:
    @pytest.mark.parametrize(
        "words",
        [
            ["review", "approve", "org/repo", "7"],
            ["review", "authorize", "org/repo!7"],
            ["ticket", "clear", "7", "org/repo"],
        ],
    )
    def test_an_approval_a_recorded_consent_and_a_clear_are_served_to_an_admins_coordinating_run_alone(
        self, words: list[str]
    ) -> None:
        route = classify([OVERLAY, *words])

        assert (route.via, route.phase, route.asker) == (Via.BRIDGED, "coordinating", ADMIN_ASKER)
        assert route.hint

    @pytest.mark.parametrize("verb", ["delete", "edit", "unreact"])
    def test_each_users_coordinator_reaches_the_shared_message_authority(self, verb: str) -> None:
        route = classify([OVERLAY, "post", verb, "--channel", "C1", "--ts", "1.2"])

        assert (route.via, route.phase, route.asker) == (Via.BRIDGED, "coordinating", "")
        assert "authenticated requester" in route.hint

    def test_the_read_only_review_sweep_stays_served_to_every_run(self) -> None:
        route = classify([OVERLAY, "post", "review-sweep", "--days", "3"])

        assert (route.via, route.phase, route.asker) == (Via.BRIDGED, "", "")

    def test_the_worker_builds_the_call_of_every_command_kept_for_an_admin(self) -> None:
        kept = {
            command
            for command, route in load_table(ROUTES_FILE).items()
            if route.asker and route.phase == "coordinating" and (row := CLI_ROWS.get(command)) and row.action
        }

        assert kept | {"post delete", "post edit", "post unreact"} == set(VERBS)

    def test_the_only_other_admin_route_is_the_message_bound_filers_restating_phase(self) -> None:
        kept = {
            (command, route.phase, route.bound, route.asker)
            for command, route in load_table(ROUTES_FILE).items()
            if route.asker and route.phase != "coordinating"
        }

        assert kept == {("asks file", "restating", Bound.MESSAGE, ADMIN_ASKER)}

    def test_an_asker_the_bridge_does_not_know_fails_the_load(self, tmp_path: Path) -> None:
        table = tmp_path / "routes.toml"
        table.write_text('[[route]]\nvia = "bridged"\nasker = "colleague"\ncommands = ["x"]\n', encoding="utf-8")

        with pytest.raises(ValueError, match="colleague"):
            load_table(table)


ISSUE = "https://gitlab.com/group/project/-/work_items/875"


class TestCreatingAndStartingATicketFromASlot:
    @pytest.mark.parametrize(
        "words", [["workspace", "ticket", ISSUE], ["intake_skipped", "start", ISSUE]], ids=["ticket", "start"]
    )
    def test_the_slot_is_sent_to_the_ticket_start_tool_and_the_worker_never_runs_the_command(
        self, words: list[str]
    ) -> None:
        route = classify([OVERLAY, *words])

        assert route.via is Via.MCP
        assert "mcp__teatree__ticket_start" in route.hint

    @pytest.mark.parametrize("verb", ["skipped", "requeue", "preview"])
    def test_the_other_intake_skipped_verbs_stay_the_operators(self, verb: str) -> None:
        assert classify([OVERLAY, "intake_skipped", verb, ISSUE]).via is Via.LOCAL


class TestACommandThatActsOnARunsOwnTaskOrTicket:
    @pytest.mark.parametrize(
        ("words", "bound"),
        [
            (["tasks", "complete", "7"], Bound.TASK),
            (["tasks", "cancel", "7"], Bound.TASK),
            (["tasks", "record-attempt", "7", "{}"], Bound.TASK),
            (["task", "complete", "7"], Bound.TASK),
            (["ticket", "transition", "42", "coding"], Bound.TICKET),
            (["lifecycle", "visit-phase", "42", "coding"], Bound.TICKET),
            (["tasks", "list"], None),
            (["ticket", "show", "42"], None),
        ],
    )
    def test_it_is_bound_by_the_table_and_a_read_or_a_list_is_not(self, words: list[str], bound: Bound | None) -> None:
        assert classify([OVERLAY, *words]).bound is bound

    def test_its_arguments_start_after_the_overlay_and_the_command_words(self) -> None:
        argv = [OVERLAY, "tasks", "complete", "7", "--note", "x"]

        assert arguments_after(argv, classify(argv)) == ["7", "--note", "x"]
        assert arguments_after(argv[1:], classify(argv[1:])) == ["7", "--note", "x"]

    def test_its_arguments_start_after_the_command_words_a_separator_split(self) -> None:
        argv = ["--", OVERLAY, "ticket", "--", "transition", "42", "--", "coding"]

        assert classify(argv).bound is Bound.TICKET
        assert arguments_after(argv, classify(argv)) == ["42", "--", "coding"]

    def test_every_bound_command_is_one_the_cli_has_so_a_rename_cannot_leave_it_unbound(self) -> None:
        known = {
            " ".join(_without_overlay(_words(record.path))) for record in command_catalogue.build_command_catalogue()
        }
        bound = [command for command, route in load_table(ROUTES_FILE).items() if route.bound is not None]

        assert len(bound) > 8, "the table binds nothing, so this guard read nothing"
        assert not _is_a_verb_of_an_overlay_tool("tool started-tickets no-such-verb"), "a made-up verb passed"
        assert sorted(c for c in bound if c not in known and not _is_a_verb_of_an_overlay_tool(c)) == []


class TestNoCommandEscapesTheTable:
    def test_every_command_the_cli_has_is_listed(self) -> None:
        unlisted = [
            record.path
            for record in command_catalogue.build_command_catalogue()
            if not classify(_words(record.path)).listed
        ]

        assert not unlisted, f"classify these in t3_routes.toml before an agent can reach them: {unlisted}"

    def test_every_listed_path_is_a_command_the_cli_has_or_its_group_or_a_leaf_with_arguments(self) -> None:
        leaves = [_without_overlay(_words(record.path)) for record in command_catalogue.build_command_catalogue()]
        groups = {tuple(leaf[:end]) for leaf in leaves for end in range(1, len(leaf) + 1)}
        commands = {tuple(leaf) for leaf in leaves}

        def resolves(path: str) -> bool:
            words = tuple(path.split())
            if words in groups or any(words[:end] in commands for end in range(1, len(words))):
                return True
            return _is_a_verb_of_an_overlay_tool(path)

        assert not resolves("no-such-group verb")
        assert sorted(path for path in load_table(ROUTES_FILE) if not resolves(path)) == []

    def test_the_catalogue_is_not_empty_or_this_guard_proves_nothing(self) -> None:
        assert len(command_catalogue.build_command_catalogue()) > 300

    def test_every_command_a_skill_quotes_is_classified_so_a_headless_run_is_never_told_to_run_a_refused_one_blind(
        self,
    ) -> None:
        quoted = _quoted_by_the_skills()
        leaves = [_without_overlay(_words(record.path)) for record in command_catalogue.build_command_catalogue()]

        assert len(quoted) > 20, "the skills quote no commands, so this guard read nothing"
        assert not _is_classified_or_a_group_of_commands_that_are("factory no-such-group", leaves)
        assert sorted(text for text in quoted if not _is_classified_or_a_group_of_commands_that_are(text, leaves)) == []

    def test_a_command_that_reads_or_changes_the_secret_store_is_never_run_from_a_slot(self) -> None:
        for argv in (
            ["secrets", "get", "x"],
            ["secrets", "set", "x"],
            ["db", "shell"],
            ["notion", "setup"],
            ["slack", "read"],
            ["credentials"],
            ["grant", "record"],
            ["grant", "repair"],
        ):
            assert classify([OVERLAY, *argv]).via is Via.REFUSED

    def test_the_writer_rules_measurement_is_bridged(self) -> None:
        assert classify([OVERLAY, "forge_writer", "measure"]).via is Via.BRIDGED

    @pytest.mark.parametrize("argv", [["db", "query"], ["worker", "status"], ["live", "list"], ["live", "inspect"]])
    def test_a_status_read_is_bridged_for_the_coordinators_run_alone(self, argv: list[str]) -> None:
        route = classify([OVERLAY, *argv])

        assert (route.via, route.phase) == (Via.BRIDGED, "coordinating")

    @pytest.mark.parametrize("verb", ["steer", "follow-up", "pause", "resume"])
    def test_steering_pausing_and_resuming_are_bridged_for_the_coordinators_run_alone(self, verb: str) -> None:
        route = classify([OVERLAY, "live", verb, "12"])

        assert (route.via, route.phase) == (Via.BRIDGED, "coordinating")


def test_a_command_listed_under_two_routes_is_an_error_not_a_silent_choice(tmp_path: Path) -> None:
    table = tmp_path / "routes.toml"
    table.write_text(
        '[[route]]\nvia = "local"\ncommands = ["run"]\n[[route]]\nvia = "refused"\ncommands = ["run"]\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="listed twice"):
        load_table(table)


def _bridged() -> dict[str, Route]:
    return {command: route for command, route in load_table(ROUTES_FILE).items() if route.via is Via.BRIDGED}


class TestWhatARunMayAskOfTheWorker:
    """A bridged command runs with the worker's keys, so each verb is placed by hand and held to the run's own work."""

    def test_a_bridged_entry_is_one_command_and_never_a_whole_group(self) -> None:
        leaves = {
            " ".join(_without_overlay(_words(record.path))) for record in command_catalogue.build_command_catalogue()
        }
        groups = {
            command
            for command in _bridged()
            if command not in leaves and any(leaf.startswith(f"{command} ") for leaf in leaves)
        }

        assert groups == set()

    @pytest.mark.parametrize("command", ["ticket critic-record", "ticket rubric-grade", "review record"])
    def test_no_run_records_the_verdict_of_a_judge(self, command: str) -> None:
        assert classify([OVERLAY, *command.split()]).via is Via.LOCAL

    @pytest.mark.parametrize(
        ("command", "phase"), [("ticket rubric-set", "planning"), ("review record-evidence", "reviewing")]
    )
    def test_the_checklist_and_the_review_evidence_belong_to_the_run_that_plans_and_the_one_that_reviews(
        self, command: str, phase: str
    ) -> None:
        route = classify([OVERLAY, *command.split(), "7"])

        assert (route.phase, route.bound) == (phase, Bound.TICKET)

    @pytest.mark.parametrize("command", ["tasks create", "ticket comment", "ticket close"])
    def test_only_the_coordinator_and_the_backlog_sweep_act_on_any_ticket(self, command: str) -> None:
        route = classify([OVERLAY, *command.split(), "7"])

        assert (route.bound, route.any_ticket_for) == (Bound.TICKET, {"coordinating", "backlog_sweep"})

    def test_what_reads_or_moves_every_tickets_work_is_kept_for_an_admins_coordinator(self) -> None:
        for command in ("db query", "logs search", "live steer", "workspace clean-all", "workspace salvage"):
            route = classify([OVERLAY, *command.split()])
            assert (route.phase, route.asker) == ("coordinating", ADMIN_ASKER), command
