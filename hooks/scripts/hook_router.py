#!/usr/bin/env python3
"""The one entry of every lifecycle hook: it picks the event's handlers and runs them in order.

Called by ``factory-hooks.json`` as ``run-hook.sh hook_router.py --event <EVENT>``. The payload is JSON on stdin; a
refusal is JSON on stdout. A call that passes leaves no output and exits 0. The handlers live in the sibling modules
(``hooks/scripts/<concern>.py``), and this file holds only the table that names them.
"""

import sys
import traceback
from pathlib import Path

# A hook runs this file as a script, so the folder that holds ``hooks/`` is put on the path for the package imports.
if str(Path(__file__).resolve().parents[2]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hooks.scripts.active_repo_tracking import handle_track_active_repo
from hooks.scripts.ai_signature_guard import handle_block_ai_signature
from hooks.scripts.answer_first_gate import handle_answer_first_gate
from hooks.scripts.attended_question_card import handle_settle_attended_question
from hooks.scripts.cache_wait_advisory import handle_warn_cache_wait
from hooks.scripts.checkout_placement_gate import handle_block_worktree_checkout
from hooks.scripts.classifier_relax_gate import handle_allow_classifier_relax_settings_write
from hooks.scripts.closure_reverify_gate import handle_closure_reverify_stop
from hooks.scripts.completion_claim_gate import handle_completion_claim_gate
from hooks.scripts.config_overwrite_guard import handle_block_config_overwrite
from hooks.scripts.consideration_gate import handle_consideration_gate
from hooks.scripts.cron_loop_shell_gate import handle_block_cron_loop_shell
from hooks.scripts.cron_tracking import handle_track_cron_jobs
from hooks.scripts.deny_circuit_breaker import reset_deny_streak
from hooks.scripts.direct_command_guard import handle_block_direct_commands
from hooks.scripts.dispatch_admission_gate import handle_dispatch_admission
from hooks.scripts.dispatch_ledger import handle_track_agents
from hooks.scripts.dispatch_seat_release import handle_subagent_stop_release
from hooks.scripts.foreign_branch_push_gate import handle_block_foreign_branch_push
from hooks.scripts.foreign_mcp_guard import handle_block_foreign_mcp_tool
from hooks.scripts.gate_bypass_guard import handle_block_gate_bypass
from hooks.scripts.general_purpose_agent_gate import handle_block_general_purpose_agent
from hooks.scripts.git_add_all_guard import handle_block_git_add_all
from hooks.scripts.glab_stale_base_remote_guard import handle_block_glab_stale_base_remote
from hooks.scripts.handlers.classifier_denial import handle_classifier_deny_stop_gate, handle_track_classifier_denial
from hooks.scripts.hook_context import stamp_hook_context
from hooks.scripts.leak_gate_failure import refuses_unread
from hooks.scripts.main_clone_guard import handle_block_main_clone_mutation
from hooks.scripts.main_thread_budget import handle_orchestrator_turn_budget_nudge, handle_reset_turn_tool_budget
from hooks.scripts.mcp_slack_write_guard import handle_block_mcp_slack_write
from hooks.scripts.merged_detection_probe_gate import handle_warn_merged_detection_probe
from hooks.scripts.mr_validator import handle_validate_mr_metadata
from hooks.scripts.orchestrator_investigation_gate import handle_enforce_orchestrator_investigation_boundary
from hooks.scripts.out_of_band_merge_guard import handle_block_out_of_band_merge
from hooks.scripts.over_cap_growth_advisory import handle_over_cap_growth_advisory
from hooks.scripts.owner_question_gate import handle_block_decision_prose
from hooks.scripts.precompact_snapshot import handle_pre_compact
from hooks.scripts.protected_branch_gate import handle_protect_default_branch
from hooks.scripts.question_mirror import handle_mirror_question_to_slack
from hooks.scripts.quote_scanner_gate import (
    handle_dispatch_prompt_quote_scanner,
    handle_dispatch_prompt_quote_scanner_on_task_create,
    handle_quote_scanner_pretool,
)
from hooks.scripts.raw_issue_write_guard import handle_block_raw_issue_write
from hooks.scripts.raw_pid_kill_guard import handle_block_raw_pid_kill
from hooks.scripts.raw_review_post_guard import handle_block_raw_review_post
from hooks.scripts.read_dedup import handle_read_dedup
from hooks.scripts.resume_admission import handle_subagent_stop_track_agent
from hooks.scripts.router_args import handle_refuse_unreadable_command, parse_args, read_input
from hooks.scripts.secret_file_print_guard import handle_block_secret_file_print
from hooks.scripts.secret_publish_gate import handle_block_secret_in_publish
from hooks.scripts.self_dm_destinations import handle_block_self_dm_via_mcp
from hooks.scripts.session_end_work_check import handle_session_end
from hooks.scripts.session_opt_in import router_on
from hooks.scripts.session_start_bootstrap import handle_session_start_bootstrap
from hooks.scripts.skill_loading_gate import handle_enforce_skill_loading
from hooks.scripts.skill_usage_tracking import handle_track_skill_usage
from hooks.scripts.standing_goal_stop_gate import handle_standing_goal_stop
from hooks.scripts.standing_grant_ask_gate import handle_block_standing_grant_ask
from hooks.scripts.stop_snapshot_slot import handle_stop_snapshot_slot
from hooks.scripts.structured_question_gate import handle_enforce_structured_question
from hooks.scripts.subagent_no_commit import handle_subagent_stop_no_commit
from hooks.scripts.unapprovable_author_create_gate import handle_block_unapprovable_author_create
from hooks.scripts.unbacked_claim_gate import handle_unbacked_claim_gate
from hooks.scripts.unbounded_wait_guard import handle_block_unbounded_wait
from hooks.scripts.uncovered_diff_gate import handle_block_uncovered_diff
from hooks.scripts.unknown_repo_push_gate import handle_block_unknown_repo_push
from hooks.scripts.verbatim_paste_gate import handle_block_verbatim_operator_paste
from hooks.scripts.void_merge_guard import handle_block_void_merge
from hooks.scripts.whole_tree_discard_guard import handle_block_whole_tree_discard

_HANDLERS: dict[str, list] = {
    "PreToolUse": [
        handle_allow_classifier_relax_settings_write,
        handle_refuse_unreadable_command,
        handle_block_config_overwrite,
        handle_block_cron_loop_shell,
        handle_protect_default_branch,
        handle_block_main_clone_mutation,
        handle_block_worktree_checkout,
        handle_block_self_dm_via_mcp,
        handle_block_mcp_slack_write,
        handle_block_foreign_mcp_tool,
        handle_quote_scanner_pretool,
        handle_dispatch_prompt_quote_scanner,
        handle_dispatch_admission,
        handle_block_secret_in_publish,
        handle_block_verbatim_operator_paste,
        handle_enforce_skill_loading,
        handle_block_general_purpose_agent,
        handle_block_direct_commands,
        handle_block_gate_bypass,
        handle_block_git_add_all,
        handle_block_whole_tree_discard,
        handle_block_raw_pid_kill,
        handle_block_unbounded_wait,
        handle_block_secret_file_print,
        handle_block_out_of_band_merge,
        handle_block_unknown_repo_push,
        handle_block_foreign_branch_push,
        handle_block_raw_review_post,
        handle_block_raw_issue_write,
        handle_block_void_merge,
        handle_validate_mr_metadata,
        handle_block_glab_stale_base_remote,
        handle_block_ai_signature,
        # AFTER handle_block_ai_signature: a raw create carrying a banned trailer
        # must surface the leak-class refusal first (fail-closed-always per
        # hooks/CLAUDE.md's "Public-surface leak" priority), not the identity one.
        handle_block_unapprovable_author_create,
        handle_block_uncovered_diff,
        handle_enforce_orchestrator_investigation_boundary,
        handle_warn_merged_detection_probe,
        handle_block_standing_grant_ask,
        handle_mirror_question_to_slack,
        handle_orchestrator_turn_budget_nudge,
        handle_warn_cache_wait,
    ],
    "PostToolUse": [
        handle_track_classifier_denial,
        handle_track_active_repo,
        handle_over_cap_growth_advisory,
        handle_track_skill_usage,
        handle_track_cron_jobs,
        handle_read_dedup,
        handle_track_agents,
        handle_settle_attended_question,
    ],
    # Nothing registered here can block — see ``_NEVER_BLOCKING_EVENTS``. The
    # skill-loading arm has MOVED to the PreToolUse ``Agent`` matcher, where the
    # dispatch prompt it demands actually exists and a deny is non-destructive.
    "TaskCreated": [handle_dispatch_prompt_quote_scanner_on_task_create],
    "InstructionsLoaded": [handle_track_skill_usage],
    "SessionStart": [handle_session_start_bootstrap],
    "PreCompact": [handle_pre_compact],
    # PostCompact deliberately NOT registered — the harness has no
    # hookSpecificOutput entry for it and discards its output. Recovery
    # runs in handle_session_start_bootstrap on source=="compact".
    "SessionEnd": [handle_session_end],
    "Stop": [
        # FIRST: a later handler that breaks the chain must not leave the next turn on this turn's counters.
        handle_reset_turn_tool_budget,
        handle_classifier_deny_stop_gate,
        handle_enforce_structured_question,
        handle_block_decision_prose,
        handle_answer_first_gate,
        handle_completion_claim_gate,
        handle_unbacked_claim_gate,
        handle_standing_goal_stop,
        handle_closure_reverify_stop,
        handle_consideration_gate,
        handle_stop_snapshot_slot,
    ],
    "SubagentStop": [handle_subagent_stop_no_commit, handle_subagent_stop_track_agent, handle_subagent_stop_release],
}

# Events whose block/deny is carried by a TOP-LEVEL ``decision`` JSON object on
# stdout and read by the harness ONLY at exit code 0. For these, exiting 2 is a
# *blocking error*: the harness ignores stdout (and the ``decision: block`` JSON
# in it) and feeds STDERR back to Claude — so an exit-2 block discards the reason
# and surfaces an empty "No stderr output" failure. PreToolUse is the exception:
# its deny is only honoured at exit code 2, so it is deliberately absent
# here and keeps exiting 2.
_JSON_DECISION_EVENTS: frozenset[str] = frozenset(
    {"Stop", "SubagentStop", "PostToolUse", "PreCompact"},
)

# Events where a block is DATA DESTRUCTION, not prevention: ``TaskCreate``
# persists the row, runs the ``TaskCreated`` hooks, then DELETES that row on any
# ``blockingError`` (verified in the installed binary). The reason never even
# arrives — ``{"continue": false}`` maps to ``preventContinuation``, while the
# tool reads only ``blockingError``, so the block that fires is the exit-2
# fallback "No stderr output". The router therefore never exits non-zero here,
# however a handler votes; a gate speaks via ``{"systemMessage": …}`` at exit 0
# (``{"decision": "block"}`` surfaces the reason but still deletes the row).
_NEVER_BLOCKING_EVENTS: frozenset[str] = frozenset({"TaskCreated"})


def main() -> None:
    args = parse_args()
    if not (handlers := _HANDLERS.get(args.event, [])):
        return

    data = read_input()
    if not data or not router_on(args.event, data):
        return

    stamp_hook_context(args.event, data)

    deny_emitted = False
    for handler in handlers:
        # A handler's own crash is cannot-evaluate: a leak gate then refuses the call, any other gate is skipped and the
        # chain goes on, so a broken gate neither blocks the tool nor disables the gates after it. The diagnostic goes
        # to stderr, never stdout, where it would read as a deny payload. A truthy return is a DECISION that stops the
        # chain: ``True`` is a deny (exit 2), the ``Verdict.ALLOW`` sentinel an explicit allow (exit 0).
        try:
            verdict = handler(data)
        except Exception as exc:  # noqa: BLE001 — crash-proof router: a broken gate fails open, a leak gate refuses.
            traceback.print_exc(file=sys.stderr)
            verdict = refuses_unread(handler.__name__, exc)
        if verdict:
            deny_emitted = verdict is True
            break

    # A PreToolUse call that ran the whole chain without a deny is genuine
    # progress: reset the deny-streak so only CONSECUTIVE identical denials
    # accumulate in the circuit breaker. A ``Verdict.ALLOW`` decision leaves
    # ``deny_emitted`` False, so a sanctioned allow resets the streak too.
    if args.event == "PreToolUse" and not deny_emitted:
        reset_deny_streak(data.get("session_id", ""))

    # Exit-code contract is per-event. A PreToolUse deny is only honoured at exit
    # code 2, its reason riding ``hookSpecificOutput`` on stdout, which the
    # harness reads even at exit 2.
    # A ``Verdict.ALLOW`` decision must NOT exit 2: the harness honours a PreToolUse
    # allow only at exit 0 with the nested envelope, so ``deny_emitted`` gates the
    # exit-2 branch and an allow falls through to the exit-0 default.
    # Stop / SubagentStop and the other top-level-``decision`` events INVERT this:
    # exit 2 is a blocking error that makes the harness discard the stdout JSON
    # and read stderr instead — so a Stop block must exit 0 to let its
    # ``{"decision":"block","reason":...}`` reach the agent. Exiting 2 there was
    # the "Stop hook fails with No stderr output" defect.
    # ``_NEVER_BLOCKING_EVENTS`` outranks both: on TaskCreated a block deletes the
    # task the tool already persisted, so no handler's vote may reach exit 2.
    if args.event in _NEVER_BLOCKING_EVENTS:
        return
    if deny_emitted and args.event not in _JSON_DECISION_EVENTS:
        sys.exit(2)


if __name__ == "__main__":
    main()
