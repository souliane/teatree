"""The factory smoke ticket is one text in one place, covers every connector and phase, and carries nothing a customer owns."""

import os
import re
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.agent_sandbox.t3_routes import Via
from teatree.agent_sandbox.t3_routes import classify as route_of
from teatree.agents.claude_cli_spawn import _FACTORY_SPAWN_SETTINGS
from teatree.agents.sdk_tool_map import held_when_text
from teatree.core.modelkit.phase_tools import tools_for_phase
from teatree.core.modelkit.phases import CANONICAL_PHASES
from teatree.core.overlay_loader import reset_overlay_cache
from teatree.forge_writer.slack_log import LOG_CHANNEL_SETTING
from teatree.forge_writes.policy import label_refusal
from teatree.forge_writes.request import classify
from teatree.loops.registry import iter_loops
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay_settings import (
    FORGE_WRITE_LABEL_ALLOWLIST,
    KNOWN_VARIANTS,
    REQUIRED_THIRD_PARTY_SERVICES,
)
from teatree.smoke import smoke_rubric
from teatree.smoke.connector_probes import CONNECTORS, WORKER_CHECKS
from teatree.smoke.slack_user_read import SET_THE_MESSAGE
from teatree.smoke.smoke_blockers import match
from teatree.smoke.smoke_check import AFTER_THE_MERGE_REQUEST, FILLED_AFTER_THE_MERGE, REPORT_ROW_RULE
from teatree.smoke.smoke_effect_checks import EFFECT_CHECKS, EFFECT_PREFIX, EFFECTS, RELIED_ON
from teatree.smoke.smoke_mailbox_checks import MAILBOX_CHECKS
from teatree.smoke.smoke_rubric import Entry, Header, Rubric
from teatree.smoke.smoke_scenario_checks import SCENARIO_CHECKS
from teatree.smoke.smoke_ticket import (
    BUILT_OR_TARGET_RULE,
    CHECK_IDS,
    CHECKS,
    MARKER,
    PHASES,
    SMOKE_LABEL,
    TARGET_IDS,
    TITLE,
    Places,
    run_id,
    smoke_ticket,
)
from teatree.smoke.smoke_worker_checks import WORKER_RUN_CHECKS
from teatree.user_secrets.guides import GUIDES

_ROOT = Path(__file__).parents[2]
_TOKEN_SHAPES = re.compile(r"glpat-|xox[abp]-|ghp_|AKIA[0-9A-Z]{8}|(?=[A-Za-z0-9+/_-]*\d)[A-Za-z0-9+/_-]{40,}")
_SET = Places(
    log_channel="logs",
    admin_channel="admin-chan",
    slack_user_read_message="message-ref",
    notion_page="page-ref",
    notion_sandbox_page="sandbox-ref",
    sentry_project="proj-ref",
    sign_in_page="https://sign-in.example.test/login",
)
_UNSET = Places(
    log_channel="logs",
    admin_channel="",
    slack_user_read_message="",
    notion_page="",
    notion_sandbox_page="",
    sentry_project="",
)
_RUN = run_id("box-a", date(2026, 11, 17))

pytestmark = pytest.mark.django_db


def _files_holding(text: str) -> list[Path]:
    return [
        path
        for root in (_ROOT / "src", _ROOT / "skills")
        for path in root.rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".md", ".toml", ".json", ".txt"}
        and text in path.read_text("utf-8")
    ]


def _rubric(*, header: Header | None = None) -> Rubric:
    entries = [
        Entry(
            check.id,
            check.capability,
            f"tested {check.id}",
            smoke_rubric.NOT_TESTABLE if check.later else smoke_rubric.WORKED,
            "ok",
            "",
        )
        for check in CHECKS
    ]
    entries[1] = Entry(
        "gitlab-read",
        "gitlab",
        "read",
        smoke_rubric.FAILED,
        "401 | the token was refused",
        "renew the token | then retry",
    )
    entries[2] = Entry("gitlab-comment", "gitlab", "note", smoke_rubric.BLOCKED, "no access", "ask for access")
    return Rubric(header or Header(_RUN, "2026-11-17", "rev-1", "box-a"), tuple(entries))


_GENERIC = (
    "identity",
    "host-readings",
    "model-routes",
    "admin-card",
    "slot-browser",
    "claim-worktree",
    "dashboard",
    "slot-ready",
    "slot-tests",
    "loops",
    "slack-mention",
    "hooks",
    "phase-skills",
    "forge-read-other",
    "control-db",
    "ticket-file",
    "slack-edit",
    "mailbox",
    "admin-pages",
)


def _block(text: str, check_id: str) -> str:
    return text.split(f"[{check_id}]", 1)[1].split("\n", 1)[0]


def _ticket_sources() -> str:
    return "\n".join(
        (_ROOT / "src/teatree/smoke" / name).read_text("utf-8")
        for name in ("smoke_ticket.py", "smoke_run_pod_checks.py")
    )


_FORBIDDING = re.compile(r"\b(never|do not|don't|must not|not allowed|forbidden|refuse)\b", re.IGNORECASE)
_STAGE_WORDS = re.compile(r"\b(stage|crm)\b", re.IGNORECASE)


def _served_to_a_coding_slot(verb: str) -> bool:
    route = route_of(verb.split())
    return route.via in {Via.BRIDGED, Via.MCP} and route.phase in {"", "coding"}


def _row(description: str, check_id: str) -> str:
    return next(line for line in description.splitlines() if f"[{check_id}]" in line)


class TestSmokeTicketConformance:
    def test_every_connector_the_overlay_requires_has_a_check_and_so_do_the_model_git_and_secrets(self) -> None:
        assert {check.capability for check in CHECKS} >= {*REQUIRED_THIRD_PARTY_SERVICES, "model", "git", "secrets"}

    def test_every_lifecycle_phase_has_an_access_check_against_the_one_phase_tool_table(self) -> None:
        assert {f"phase-{phase}" for phase in PHASES} <= set(CHECK_IDS)
        assert set(PHASES) <= CANONICAL_PHASES
        assert all(tools_for_phase(phase) for phase in PHASES)

    def test_each_phase_row_counts_search_as_present_when_the_run_had_the_shell(self) -> None:
        acts = [check.act for check in CHECKS if check.id.startswith("phase-") and check.id != "phase-skills"]

        assert len(acts) == len(PHASES)
        assert all(held_when_text() in act and "search_files: Glob or Grep or the shell" in act for act in acts)

    def test_the_connectors_a_user_plugs_in_later_are_listed_as_not_testable_yet(self) -> None:
        later = {check.id for check in CHECKS if check.later}

        assert later == {"mail", "slack-personal", "gitlab-personal", "notion-personal"}

    def test_every_check_line_is_marked_built_or_target_and_the_ticket_says_only_a_built_one_is_a_fault(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description
        rows = {check.id: _row(text, check.id) for check in CHECKS}

        assert {check_id for check_id, row in rows.items() if f"[{check_id}] Target, not built yet: " in row} == (
            TARGET_IDS
        )
        assert all(f"[{check_id}] Built. " in row for check_id, row in rows.items() if check_id not in TARGET_IDS)
        assert BUILT_OR_TARGET_RULE in text

    def test_a_connector_row_says_a_token_can_be_stored_only_when_a_guide_stores_it(self) -> None:
        claims = {check.capability for check in CHECKS if "can store this token" in check.later}

        assert claims == {"slack", "gitlab", "notion"}
        assert claims <= set(GUIDES)

    def test_every_check_names_the_one_object_it_may_touch_and_the_evidence_it_reports(self) -> None:
        assert all(check.safe_object.strip() and check.evidence.strip() for check in CHECKS)

    def test_check_ids_are_unique_and_the_run_has_70_besides_its_connector_and_effect_rows(self) -> None:
        assert len(set(CHECK_IDS)) == len(CHECK_IDS) == 70 + 2 * len(CONNECTORS) + len(EFFECTS)

    def test_the_generic_checks_the_last_weeks_of_work_asked_for_are_in_the_run(self) -> None:
        assert set(_GENERIC) <= set(CHECK_IDS)
        assert len(_GENERIC) == 19

    def test_every_check_is_one_line_and_names_no_ticket_number(self) -> None:
        fields = [(check.act, check.safe_object, check.evidence) for check in CHECKS]

        assert all("\n" not in text for row in fields for text in row)
        assert not [row for row in fields if any(re.search(r"[#!]\d+", text) for text in row)]

    def test_the_merge_and_the_closing_of_the_issue_are_checks_that_follow_the_merge_request_and_its_pipeline(
        self,
    ) -> None:
        assert CHECK_IDS[CHECK_IDS.index("gitlab-merge-request") :][:4] == (
            "gitlab-merge-request",
            "ci",
            "merge",
            "issue-closed",
        )

    def test_the_description_names_every_check_and_no_customer_path_or_token(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description

        assert all(f"[{check_id}]" in text for check_id in CHECK_IDS)
        assert not [name for name in KNOWN_VARIANTS if name.casefold() in text.casefold()]
        assert "Clients/" not in text
        assert _TOKEN_SHAPES.search(text) is None

    def test_the_description_makes_the_merge_request_real_and_the_self_review_come_first(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description

        assert "ready and not draft" in text
        assert "only after the code review verdict is recorded" in text
        assert "Push the branch with `t3 push` (the worker publishes it)" in _row(text, "gitlab-merge-request")
        assert "open the merge request with the pr_create tool" in _row(text, "gitlab-merge-request")
        assert "the merge and the closing of this issue" in text
        assert "closing keyword" not in text
        assert smoke_rubric.PATH in text

    def test_no_smoke_text_forbids_the_merge_or_the_closing_the_run_must_end_in(self) -> None:
        smoke_sources = [
            *(_ROOT / "src/teatree/smoke").glob("smoke_*.py"),
            _ROOT / "src/teatree/ops/management/commands/smoke.py",
        ]
        smoke_text = "\n".join(path.read_text("utf-8") for path in smoke_sources).casefold()

        assert not [phrase for phrase in ("never merge", "never close", "never closes") if phrase in smoke_text]

    def test_the_title_the_marker_and_the_rubric_path_are_each_written_in_one_source_file(self) -> None:
        assert [len(_files_holding(text)) for text in (TITLE, MARKER, "SMOKE_RUBRIC")] == [1, 1, 1]

    def test_the_rubric_round_trips_from_its_writer_to_its_parser(self) -> None:
        rubric = _rubric()

        assert smoke_rubric.parse(f"intro\n\n{smoke_rubric.render(rubric)}\nmore text") == rubric

    def test_the_rubric_totals_count_each_result_and_only_failed_and_blocked_need_a_fix(self) -> None:
        rubric = _rubric()

        assert rubric.totals[smoke_rubric.FAILED] == rubric.totals[smoke_rubric.BLOCKED] == 1
        assert rubric.totals[smoke_rubric.NOT_TESTABLE] == 4
        assert [entry.id for entry in rubric.needing_a_fix] == ["gitlab-read", "gitlab-comment"]
        assert "- Totals: worked " in smoke_rubric.render(rubric)

    def test_a_row_with_an_unknown_result_is_not_read(self) -> None:
        text = f"| {' | '.join(smoke_rubric.COLUMNS)} |\n| --- | --- | --- | --- | --- | --- |\n| git | git | t | maybe | e | |\n"

        assert smoke_rubric.parse(text).entries == ()

    def test_the_description_asks_for_the_header_the_parser_reads(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description

        assert f"`- Run: {_RUN}`" in text
        assert "`- Instance: box-a`" in text
        assert smoke_rubric.parse(smoke_rubric.render(_rubric())).header == Header(_RUN, "2026-11-17", "rev-1", "box-a")

    def test_the_run_id_names_the_box_and_the_day(self) -> None:
        assert _RUN == "smoke-box-a-20261117"

    def test_the_issue_carries_the_run_marker_the_box_label_and_the_smoke_label(self) -> None:
        ticket = smoke_ticket(_RUN, "box-a", _SET)

        assert f"{MARKER} {_RUN}" in ticket.description.splitlines()
        assert _RUN in ticket.title
        assert ticket.labels == ["factory::box-a", SMOKE_LABEL]

    def test_the_writer_lets_every_label_of_the_smoke_issue_through_and_the_one_the_run_toggles(self) -> None:
        labels = {"labels": ["factory::box-a", SMOKE_LABEL, "nit"]}

        assert label_refusal(classify("POST", "projects/42/issues"), labels, FORGE_WRITE_LABEL_ALLOWLIST) == ""

    def test_an_unset_sandbox_is_a_blocked_entry_with_its_fix_never_a_skipped_step(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _UNSET).description

        assert "no admin channel configured" in text
        assert "no sandbox page" in text
        assert "t3 teatree config_setting set admin_card_channel" in text
        assert '"smoke_notion_sandbox_page": <page id>' in text

    def test_the_fix_of_an_unset_place_names_the_overlay_entry_the_run_reads_and_no_per_key_command(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _UNSET).description

        assert "config_setting set smoke_" not in text
        assert text.count(f"t3 teatree config_setting set overlays <quoted JSON> with the {FACTORY_OVERLAY} entry") == 4

    def test_the_slot_browser_row_loads_the_sign_in_page_the_setting_names_and_an_unnamed_one_is_blocked(self) -> None:
        named = _block(smoke_ticket(_RUN, "box-a", _SET).description, "slot-browser")
        unnamed = _block(smoke_ticket(_RUN, "box-a", _UNSET).description, "slot-browser")

        assert "https://sign-in.example.test/login" in named
        assert "no sign-in page named" in unnamed
        assert '"smoke_sign_in_page": <sign-in page URL of the test environment>' in unnamed

    def test_a_place_set_in_the_overlay_entry_is_the_place_the_run_reads(self) -> None:
        entry = {
            "smoke_notion_page": "page-ref",
            "smoke_notion_sandbox_page": "sandbox-ref",
            "smoke_slack_user_read_message": "message-ref",
        }
        registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: entry}})
        reset_overlay_cache()
        try:
            with patch("teatree.config.load_config", return_value=registry):
                places = Places.current()
        finally:
            reset_overlay_cache()

        assert (places.notion_page, places.notion_sandbox_page, places.slack_user_read_message) == (
            "page-ref",
            "sandbox-ref",
            "message-ref",
        )

    def test_the_log_channel_the_run_reads_is_named_by_the_id_the_history_read_accepts(self) -> None:
        registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: {}}})
        reset_overlay_cache()
        try:
            with (
                patch("teatree.config.load_config", return_value=registry),
                patch.dict(os.environ, {LOG_CHANNEL_SETTING: "C0WRITELOG"}),
            ):
                places = Places.current()
        finally:
            reset_overlay_cache()

        assert places.log_channel == "C0WRITELOG"
        assert "slack_channel_history for the channel C0WRITELOG." in smoke_ticket(_RUN, "box-a", places).description

    def test_a_named_sandbox_reaches_the_agent_and_nothing_is_reported_unset(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description

        assert all(name in text for name in ("admin-chan", "sandbox-ref", "page-ref", "proj-ref"))
        assert "none is" not in text

    def test_the_git_check_creates_the_tickets_worktree_and_no_text_names_a_dedicated_slack_channel(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description

        assert "Create the worktree of this ticket" in text
        assert "make the factory branch" not in text
        assert [len(_files_holding(name)) for name in ("smoke_slack_channel", "SMOKE_SLACK_CHANNEL")] == [0, 0]

    def test_the_integration_checks_run_the_read_and_write_back_probes_of_every_connector_in_the_registry(self) -> None:
        by_id = {check.id: check for check in CHECKS}
        text = smoke_ticket(_RUN, "box-a", _SET).description

        for connector in CONNECTORS:
            read, write = by_id[f"{connector.key}-read"], by_id[f"{connector.key}-write"]
            assert read.act.startswith(f"Run the read probe of the {connector.label} connector on its test stage.")
            assert write.act.startswith(
                "Run its write-back probe: read one value, write the same value back, read it again."
            )
            assert (read.after_merge, write.after_merge) == (True, True)
            assert "never a value" in write.evidence
            assert connector.read_command not in text

    def test_the_smoke_files_name_no_integration_no_variant_and_no_customer(self) -> None:
        names = ("billingapi", "crm", *KNOWN_VARIANTS)
        sources = {
            name: (_ROOT / "src/teatree/smoke" / name).read_text("utf-8").casefold()
            for name in (
                "smoke_ticket.py",
                "smoke_run_pod_checks.py",
                "smoke_rubric.py",
                "smoke_followup.py",
                "smoke_blockers.py",
            )
        }

        assert {name: [word for word in names if word.casefold() in text] for name, text in sources.items()} == {
            name: [] for name in sources
        }

    def test_the_run_touches_the_factorys_own_objects_and_the_test_environment_and_says_nothing_else_about_it(
        self,
    ) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description
        source = _ticket_sources()

        assert "It touches the factory's own objects and the test environment." in text
        assert "no object people use" not in text + source
        assert "no customer data" not in text + source

    def test_no_sentence_of_the_smoke_ticket_forbids_reading_or_writing_the_stage(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description
        source = _ticket_sources()
        sentences = [
            part for blob in (text, source) for line in blob.splitlines() for part in re.split(r"(?<=[.;:]) ", line)
        ]

        assert [
            sentence for sentence in sentences if _STAGE_WORDS.search(sentence) and _FORBIDDING.search(sentence)
        ] == []

    def test_the_dashboard_check_runs_one_named_browser_scenario_on_sample_data_and_keeps_one_screenshot_as_evidence(
        self,
    ) -> None:
        check = next(check for check in CHECKS if check.id == "dashboard-e2e")
        text = smoke_ticket(_RUN, "box-a", _SET).description

        assert check.capability == "dashboard in a browser"
        assert check.act.startswith(
            "Run one named dashboard browser scenario headless in the slot against a dashboard started on sample data, "
            "and save one screenshot of the page."
        )
        assert "e2e/dash/test_health.py::test_verdict_lead_and_the_three_bands_render" in check.act
        assert "T3_E2E_ARTIFACTS_DIR" in check.act
        assert "sample data, slot-local" in check.act
        assert "blocked, not failed" in check.act
        assert check.safe_object == "A throwaway dashboard on sample data; no factory data."
        assert check.evidence == "the scenario name, passed or failed, screenshot saved or not"
        assert "[dashboard-e2e]" in text
        assert "slot-browser" in CHECK_IDS

    def test_the_user_token_read_check_names_one_message_by_the_setting_and_reports_no_text(self) -> None:
        check = next(check for check in CHECKS if check.id == "slack-read-user-token")
        text = smoke_ticket(_RUN, "box-a", _SET).description

        assert "{slack_user_read_message}" in check.act
        assert "message-ref" in text
        assert "bot token alone cannot read it" in check.act
        assert check.safe_object == "The one message the ticket names."
        assert check.evidence == "the author id, the timestamp and the length of the text, never the text or a token"

    def test_an_unnamed_message_is_a_blocked_entry_with_its_exact_command(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _UNSET).description

        assert "no message named" in text
        assert SET_THE_MESSAGE in text

    def test_the_smoke_files_name_no_slack_tool_method_workspace_or_channel(self) -> None:
        sources = "\n".join(path.read_text("utf-8") for path in (_ROOT / "src/teatree/smoke").glob("smoke_*.py"))

        assert not re.search(
            r"conversations\.\w+|users\.info|\.slack\.com|\b[CDG](?=[A-Z0-9]*\d)[A-Z0-9]{8,}\b", sources
        )

    def test_every_check_the_worker_runs_is_a_row_of_the_ticket_that_the_slot_records_as_not_testable_yet(self) -> None:
        after_merge = {check.id for check in CHECKS if check.after_merge}

        assert set(WORKER_CHECKS) <= after_merge
        assert {check.id for check in (*WORKER_RUN_CHECKS, *SCENARIO_CHECKS, *EFFECT_CHECKS)} == set(WORKER_CHECKS) - {
            "slack-read-user-token"
        }

    def test_every_verb_a_slot_run_check_needs_the_worker_for_is_served_to_a_coding_slot(self) -> None:
        needing = {check.id: check.worker_verbs for check in CHECKS if check.worker_verbs}
        not_served = {
            check_id: verbs for check_id, verbs in needing.items() if not all(map(_served_to_a_coding_slot, verbs))
        }

        assert {"model", "secrets", "forge-read-other"} <= set(needing)
        assert not_served == {}
        assert not {check.id for check in (*WORKER_RUN_CHECKS, *SCENARIO_CHECKS)} & set(needing)

    def test_the_shipping_run_leaves_the_merge_request_and_pipeline_rows_to_the_follow_up_after_the_merge(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description
        after_merge = [check.id for check in CHECKS if check.after_merge]

        assert {"gitlab-merge-request", "ci", "merge", "issue-closed"} <= set(after_merge)
        assert [check_id for check_id in after_merge if FILLED_AFTER_THE_MERGE not in _row(text, check_id)] == []
        assert [
            check.id for check in CHECKS if not check.after_merge and FILLED_AFTER_THE_MERGE in _row(text, check.id)
        ] == []
        assert "Read the state of the head pipeline" not in text

    def test_the_mailbox_rows_reach_the_task_the_setting_smoke_live_task_names(self) -> None:
        named = smoke_ticket(_RUN, "box-a", replace(_SET, smoke_live_task="41")).description
        unnamed = smoke_ticket(_RUN, "box-a", _SET).description

        for check_id in ("mailbox-peers", "mailbox"):
            assert "task 41" in _row(named, check_id)
            assert "the live coordinator peer" in _row(unnamed, check_id)

    def test_the_mailbox_rows_cover_peers_a_keyed_send_with_its_repeat_the_inbox_and_the_wait(self) -> None:
        acts = {check.id: check.act for check in MAILBOX_CHECKS}
        text = smoke_ticket(_RUN, "box-a", _SET).description

        assert list(acts) == ["mailbox-peers", "mailbox", "mailbox-inbox", "mailbox-wait"]
        assert all(f"[{check_id}]" in text for check_id in acts)
        assert "agent_mailbox_peers" in acts["mailbox-peers"]
        assert "same key" in acts["mailbox"]
        assert "the repeat returns the first receipt" in acts["mailbox"]
        assert "accepted_current_turn or accepted_new_turn within 60 seconds" in acts["mailbox"]
        assert "agent_mailbox_inbox" in acts["mailbox-inbox"]
        assert "agent_mailbox_wait" in acts["mailbox-wait"]
        assert match("mailbox no peer").key == "mailbox-no-peer"
        assert all("never" in check.evidence or "number" in check.evidence for check in MAILBOX_CHECKS)

    def test_every_check_only_an_open_merge_request_can_prove_is_a_report_row_the_first_review_never_holds_on(
        self,
    ) -> None:
        needs_the_merge_request = {
            check.id
            for check in CHECKS
            if "merge request" in f"{check.act} {check.safe_object}"
            and check.id != "dashboard-e2e"
            # An effect row reads what a loop already produced; it needs no merge request of the run open.
            and not check.id.startswith(EFFECT_PREFIX)
        }

        assert {check.id for check in CHECKS if check.after_merge_request} == needs_the_merge_request
        assert {
            "code-review",
            "gitlab-merge-request",
            "ci",
            "merge",
            "issue-closed",
            "identity",
        } <= needs_the_merge_request

    def test_the_description_marks_each_report_row_and_says_once_that_the_plan_never_makes_it_a_criterion(self) -> None:
        text = smoke_ticket(_RUN, "box-a", _SET).description
        blocks = {block.split("]", 1)[0]: block for block in re.split(r"\n\d+\. \[", text)[1:]}

        assert text.count(REPORT_ROW_RULE) == 1
        assert {check_id for check_id, block in blocks.items() if AFTER_THE_MERGE_REQUEST in block} == {
            check.id for check in CHECKS if check.after_merge_request
        }

    def test_the_report_row_rule_is_written_in_one_source_file(self) -> None:
        assert [path.name for path in _files_holding(AFTER_THE_MERGE_REQUEST)] == ["smoke_check.py"]
        assert [path.name for path in _files_holding("never an acceptance criterion of the plan")] == ["smoke_check.py"]

    def test_the_merge_request_row_reports_the_forge_token_variables_by_name_only(self) -> None:
        check = next(check for check in CHECKS if check.id == "gitlab-merge-request")

        assert "the names of any forge token variables in the run's environment, never a value" in check.evidence

    def test_the_mirrored_hooks_row_commits_in_a_private_checkout_and_reads_blocked_without_one(self) -> None:
        check = next(check for check in CHECKS if check.id == "slot-mirrored-hooks")

        assert CHECK_IDS[CHECK_IDS.index("hooks") + 1] == "slot-mirrored-hooks"
        assert "In this run's checkout of a private repository" in check.act
        assert "push nothing" in check.act
        assert "record this entry as blocked, evidence 'no private checkout'" in check.act
        assert "the mirrored hook repositories by name" in check.evidence

    def test_the_factory_settings_row_reads_the_setting_the_spawn_turns_off_and_reports_no_file_text(self) -> None:
        check = next(check for check in CHECKS if check.id == "factory-settings")

        assert _FACTORY_SPAWN_SETTINGS["autoMemoryEnabled"] is False
        assert "autoMemoryEnabled is false and the directory holds no file" in check.act
        assert check.evidence.endswith("never a file's text")
        assert not check.after_merge

    def test_every_loop_of_the_registry_is_proven_by_its_effect_in_the_smoke_run(self) -> None:
        proven = {loop for effect in EFFECTS for loop in effect.loops}

        assert {loop.name for loop in iter_loops()} - proven == set()
        assert proven - {loop.name for loop in iter_loops()} == set()

    def test_every_automation_relied_on_names_a_check_of_the_run_and_every_effect_row_proves_something(self) -> None:
        assert set(RELIED_ON.values()) - set(CHECK_IDS) == set()
        assert [effect.id for effect in EFFECTS if not effect.loops and effect.id not in RELIED_ON.values()] == []
        assert all(effect.id.startswith(EFFECT_PREFIX) for effect in EFFECTS)

    def test_an_effect_row_a_deploy_cannot_prove_says_why_and_a_provable_one_has_its_probe(self) -> None:
        assert all((effect.probe is None) == bool(effect.unprovable) for effect in EFFECTS)
        assert all(effect.id in WORKER_CHECKS for effect in EFFECTS)
