"""The unified known-key set every ``config_setting`` surface consults.

One dict uniting the four config-key registries — the ``UserSettings`` DB
partition (``OVERLAY_OVERRIDABLE_SETTINGS``), the injected registries
(``REGISTRY_SETTINGS``), the cold-read keys (``COLD_SETTINGS``), and the
pre-Django cold-hook gate flags (``COLD_HOOK_SETTINGS``) — each mapped to its
write-time parser. The CLI ``config_setting`` command and the MCP
``config_setting_get`` read tool both resolve key-ness through THIS dict, so
the two surfaces can never disagree about which keys exist: a key the CLI can
``set`` is a key the MCP read reports ``known``.

Membership here answers "is this key a live SETTING". What a key OUTSIDE the union
is — retired, internal runtime state, or an orphan — is
``teatree.config.stored_row_health``, which builds on this dict.

A leaf below the two registry modules (imports them, imported by neither), so
it closes the union without an import cycle.
"""

from collections.abc import Callable
from typing import Any

from teatree.config.registries import COLD_HOOK_SETTINGS, COLD_SETTINGS, REGISTRY_SETTINGS, ColdHookSetting
from teatree.config.setting_registries import OVERLAY_OVERRIDABLE_SETTINGS

#: Every key with NO ``UserSettings`` field, paired with the entry that declares it —
#: parser AND shipped default. The resolver's default authority reads this side; the
#: write-validation surfaces below read the parser side.
SETTING_ENTRIES: dict[str, ColdHookSetting] = {**REGISTRY_SETTINGS, **COLD_SETTINGS, **COLD_HOOK_SETTINGS}

ALL_KNOWN_CONFIG_SETTINGS: dict[str, Callable[[Any], Any]] = {
    **OVERLAY_OVERRIDABLE_SETTINGS,
    **{key: entry.parse for key, entry in SETTING_ENTRIES.items()},
}

RENAMED_CONFIG_SETTINGS = {
    "speed": "wip",
    "headless_max_turns": "agent_max_turns",
    "low_power_auto_engage": "token_outage_auto_engage",
    "low_power_preset_name": "token_outage_preset_name",
    "orca_router_pass_path": "openai_compatible_credential_entry",
    "orca_router_name": "openai_compatible_model",
    "orca_router_lane": "openai_compatible_lane",
    "todo_sweep_recheck_interval_hours": "task_sweep_recheck_interval_hours",
}

RETIRED_CONFIG_SETTINGS = {
    "intake_ram_per_agent_gb": "retired: measured admission sizes all work",
    "intake_ram_reserve_gb": "retired: measured admission sizes all work",
    "max_concurrent_auto_starts": "retired: measured admission sizes all work",
    "write_wip": "retired: measured admission sizes all work",
    "merge_wip": "retired: measured admission sizes all work",
    "boost_concurrency": "retired: measured admission sizes all work",
    "issue_implementer_max_concurrent": "retired: measured admission sizes all work",
    "branch_prefix": "retired: a branch prefix is the repository row's branch_prefix, else the mode's",
    "agent_phase_models": "retired: a stage's model is the model field of its agent_stage_models entry",
    "agent_phase_harness": "retired: a stage's harness is the harness field of its agent_stage_models entry",
    "ask_before_post_on_behalf": "retired: no readers; posting uses resolve_on_behalf_verdict",
    "admission_write_concurrency_per_core": "retired: measured admission sizes all work",
    "cheap_phase_admission_ceiling": "retired: measured admission sizes all work",
    "agent_compaction_keep_recent": "retired: compaction keeps a fixed number of recent tool results",
    "eval_local_skill": "retired: no readers",
    "forge_write_log_channel": (
        "retired: the forge write log channel is the writer's FACTORY_FORGE_WRITER_LOG_CHANNEL_ID"
    ),
    "forge_write_log_channel_id": (
        "retired: the forge write log channel is the writer's FACTORY_FORGE_WRITER_LOG_CHANNEL_ID"
    ),
    "ask_before_creating_news_tickets": "retired: article decisions settle during the news scan",
    "provision_ram_ceiling_percent": "retired: provisioning reads the admission governor's available-memory floor",
    "speak": "retired: the factory has no speech output; spoken DMs were removed",
    "on_behalf_auto_actions": "retired: the active preset's allowed_actions decides every on-behalf action",
    "test_worker_ram_gb": "retired: test parallelism is sized from measured memory, never a configured worker size",
    "max_concurrent_local_stacks": "retired: a local stack start is held by the host memory floor, never by a count",
    "pr_review_backend": "retired: the self-authored-PR review runs on the Claude reviewer lane only",
    "review_backend_cooldown_hours": "retired: the self-authored-PR review has one backend, so none is parked",
    "eval_ci_account_allowlist": "retired: the evaluation account list setting went with the evaluation pool",
    "headless_authoring_gate_enabled": "retired: the session authoring gate was removed",
    "brief_anchor_gate_enabled": "retired: the dispatch brief-anchor gate was removed",
    "orchestrator_bash_gate_enabled": "retired: a heavy orchestrator command gets a yield reminder, never a refusal",
    "admission_priority_marks": "retired: no ticket mark ranks; expedite ranks next after own merge request fixes",
    "loop_lane_seats": "retired: every task a loop creates is seated at once, so no seat count applies to it",
    "admission_settle_seconds": "retired: a fixed value in code, never tuned on a running box",
    "architectural_review_after_merge_count": "retired: a fixed value in code, never tuned on a running box",
    "architectural_review_cadence_hours": "retired: a fixed value in code, never tuned on a running box",
    "architectural_review_skill": "retired: a fixed value in code, never tuned on a running box",
    "backlog_sweep_skill": "retired: a fixed value in code, never tuned on a running box",
    "directive_intake_per_tick": "retired: a fixed value in code, never tuned on a running box",
    "directive_verify_days": "retired: a fixed value in code, never tuned on a running box",
    "docs_refresh_max_pages": "retired: a fixed value in code, never tuned on a running box",
    "docs_refresh_skill": "retired: a fixed value in code, never tuned on a running box",
    "dogfood_smoke_skill": "retired: a fixed value in code, never tuned on a running box",
    "pull_main_clone_cadence_hours": "retired: a fixed value in code, never tuned on a running box",
    "review_nag_max_interval_days": "retired: a fixed value in code, never tuned on a running box",
    "scanning_news_cadence_hours": "retired: a fixed value in code, never tuned on a running box",
    "scanning_news_skill": "retired: a fixed value in code, never tuned on a running box",
    "self_improve_owner_wait_minutes": "retired: a fixed value in code, never tuned on a running box",
    "session_stale_after_hours": "retired: a fixed value in code, never tuned on a running box",
    "snapshot_warmer_max_age_days": "retired: a fixed value in code, never tuned on a running box",
    "task_sweep_recheck_interval_hours": "retired: a fixed value in code, never tuned on a running box",
    "issue_implementer_label": "retired: no label admits a merge request to review",
    "billing_cycle_anchor_day": "retired: a fixed value in code, never tuned on a running box",
    "admission_pressure_shed_at": "retired: a fixed value in code, never tuned on a running box",
    "agent_session_model": "retired: the session follows the person's own Claude settings",
    "self_improve_enabled": "retired: the self-improve monitor is on unless the deployment switches it off",
    "agent_session_effort": "retired: the session follows the person's own Claude settings",
    "agent_session_permission_mode": "retired: the session follows the person's own Claude settings",
    "dream_requires_approval": "retired: a dream lesson always waits for an admin to apply it on the digest card",
    "ask_before_backlog_sweep_closes": "retired: a backlog sweep always asks before it closes anything",
    "handover_mirror_path": "retired: the mirror directory is a fixed path in code",
    "substrate_self_signoff": "retired: never set; a recorded substrate_auto_merge grant is the standing yes",
    "bulk_close_threshold": "retired: a fixed value in code, never tuned on a running box",
    "substrate_auto_merge_authorized_by": "retired: a recorded grant naming substrate_auto_merge says it",
    "schema_readiness_gate_enabled": "retired: the check is always on; no switch turns it off",
    "answer_first_gate_enabled": "retired: the check is always on; no switch turns it off",
    "completion_claim_gate_enabled": "retired: the check is always on; no switch turns it off",
    "config_overwrite_gate_enabled": "retired: the check is always on; no switch turns it off",
    "cron_loop_shell_gate_enabled": "retired: the check is always on; no switch turns it off",
    "general_purpose_agent_gate_enabled": "retired: the check is always on; no switch turns it off",
    "git_add_all_gate_enabled": "retired: the check is always on; no switch turns it off",
    "glab_stale_base_remote_gate_enabled": "retired: the check is always on; no switch turns it off",
    "main_clone_guard_gate_enabled": "retired: the check is always on; no switch turns it off",
    "mcp_slack_write_gate_enabled": "retired: the check is always on; no switch turns it off",
    "owner_question_gate_enabled": "retired: the check is always on; no switch turns it off",
    "raw_pr_create_gate_enabled": "retired: the check is always on; no switch turns it off",
    "self_dm_gate_enabled": "retired: the check is always on; no switch turns it off",
    "standing_goal_stop_gate_enabled": "retired: the check is always on; no switch turns it off",
    "standing_grant_ask_gate_enabled": "retired: the check is always on; no switch turns it off",
    "unbacked_claim_gate_enabled": "retired: the check is always on; no switch turns it off",
    "unknown_repo_push_gate_enabled": "retired: the check is always on; no switch turns it off",
    "verbatim_paste_gate_enabled": "retired: the check is always on; no switch turns it off",
    "worktree_containment_gate_enabled": "retired: the check is always on; no switch turns it off",
    "no_self_reviewer_assign_gate_enabled": "retired: the check was removed",
    "orchestrator_boundary_agent_gate_enabled": "retired: the check was removed",
    "orchestrator_delegation_gate_enabled": "retired: the check was removed",
    "plan_edit_gate_enabled": "retired: the check was removed",
    "single_branch_repo_gate_enabled": "retired: the check was removed",
    "forced_repro_gate_enabled": "retired: the check was removed",
    "visible_plan_gate_enabled": "retired: the check was removed",
    "single_branch_repos": "retired: the single-branch-repo check was removed",
    "loop_cadence_seconds": "retired: a fixed value in code, never tuned on a running box",
    "repo_mode": "retired: the overlay answers fix or report per repository",
    "colleague_repo_url_pattern": "retired: the overlay answers fix or report per repository",
    "solo_repo_url_pattern": "retired: the overlay answers fix or report per repository",
    "token_outage_preset_name": "retired: the token-outage escape always engages the preset named token-outage",
    "danger_gate_fail_open": "retired: never set; a gate that cannot evaluate refuses",
    "admit_colleague_prs_to_board": "retired: colleague pull requests always reach the review board",
    "autoload": "retired: the plugin engages in a session that loads the session skill",
    "auto_update_require_green_main": "retired: self-update was removed; no updater pulls code onto a running factory",
    "disk_warn_free_gb": "retired: a fixed value in code, never tuned on a running box",
    "disk_crit_free_gb": "retired: a fixed value in code, never tuned on a running box",
    "disk_free_target_gb": "retired: a fixed value in code, never tuned on a running box",
    "disk_inode_crit_free_percent": "retired: a fixed value in code, never tuned on a running box",
    "ram_warn_avail_gb": "retired: a fixed value in code, never tuned on a running box",
    "ram_crit_avail_gb": "retired: a fixed value in code, never tuned on a running box",
    "artifact_idle_days": "retired: a fixed value in code, never tuned on a running box",
    "orphan_group_min_age_hours": "retired: a fixed value in code, never tuned on a running box",
    "issue_intake_pass_budget_seconds": "retired: a fixed value in code, never tuned on a running box",
    "task_result_retention_days": "retired: a fixed value in code, never tuned on a running box",
    "task_attempt_retention_days": "retired: a fixed value in code, never tuned on a running box",
    "db_backup_retention_days": "retired: a fixed value in code, never tuned on a running box",
    "workspace_scratch_retention_days": "retired: a fixed value in code, never tuned on a running box",
    "disk_cache_allowlist": "retired: a fixed list in code, never tuned on a running box",
    "disk_reclaim_enabled": "retired: the disk reclaim always runs",
    "scratch_sweep_root": "retired: the scratch sweep resolves its root from the venue",
    "scratch_retention_days": "retired: the scratch sweep always runs at a fixed window",
    "transcript_retention_days": "retired: one fixed 30-day window in code serves both transcript rules",
    "dream_transcript_keep_days": "retired: one fixed 30-day window in code serves both transcript rules",
    "dashboard_logo": "retired: the overlay declares the dashboard brand in code, and the box name is its hostname",
    "dashboard_title": "retired: the overlay declares the dashboard brand in code, and the box name is its hostname",
    "dashboard_instance_label": (
        "retired: the overlay declares the dashboard brand in code, and the box name is its hostname"
    ),
    "dream_memory_promote": "retired: the dream pass always promotes a core-gap memory to a fix",
    "dogfood_smoke_overlay": "retired: the overlay declares it in code",
    "scanner_overlay_scope": "retired: the overlay declares it in code",
    "ban_close_trailers_on_namespaces": "retired: the overlay declares it in code",
    "self_forge_identities": "retired: derived from each forge token's own login at worker boot",
    "approved_recipe_sha": "retired: never set; no recipe is approved by a stored hash",
    "agent_shell_max_output_bytes": "retired: a fixed value in code, never tuned on a running box",
    "agent_compaction_keep_tool_results": "retired: a fixed value in code, never tuned on a running box",
    "pydantic_ai_max_tokens": "retired: a fixed value in code, never tuned on a running box",
    "pydantic_ai_request_limit": "retired: a fixed value in code, never tuned on a running box",
    "envelope_stop_gate_refusals": "retired: a fixed value in code, never tuned on a running box",
    "work_ceiling_minutes": "retired: a fixed value in code, never tuned on a running box",
    "agent_max_turns": "retired: a fixed value in code, never tuned on a running box",
    "orchestrator_turn_budget": "retired: a fixed value in code, never tuned on a running box",
    "orchestrator_turn_wall_clock_seconds": "retired: a fixed value in code, never tuned on a running box",
    "subagent_spawn_ceiling": "retired: a fixed value in code, never tuned on a running box",
    "watchdog_max_runtime_seconds": "retired: a fixed value in code, never tuned on a running box",
    "hook_validator_timeout_seconds": "retired: a fixed value in code, never tuned on a running box",
    "regulated_path_model_allowlist": "retired: never set; no model allowlist gates a regulated path",
    "provision_fast_step_timeout_seconds": "retired: a fixed value in code, never tuned on a running box",
    "provision_slow_threshold_seconds": "retired: a fixed value in code, never tuned on a running box",
    "provision_step_timeout_seconds": "retired: a fixed value in code, never tuned on a running box",
    "forge_pool_max_connections": "retired: a fixed value in code, never tuned on a running box",
    "watchdog_max_cost_usd": "retired: no spend cap of any kind remains",
    "ticket_budget_max_cost_usd": "retired: no spend cap of any kind remains",
    "metered_token_ceiling": "retired: no spend cap of any kind remains",
    "metered_spend_window_hours": "retired: no spend cap of any kind remains",
    "watchdog_max_turns": "retired: no run is stopped by a turn count; the per-run turn ceiling is fixed in code",
    "timeouts": "retired: the lifecycle timeouts are constants in teatree.timeouts",
    "agent_advisor_model": "retired: the advisor always runs on the frontier tier model",
    "sdk_monthly_credit_usd": "retired: spend is shown with no credit denominator",
    "autonomy": "retired: the factory always runs at full autonomy",
    "mode": "retired: the factory always ships end to end",
    "wip": "retired: the work scheduling posture is fixed at boost; measured admission sizes all work",
    "require_human_approval_to_merge": "retired: a merge always needs a recorded human approver for substrate",
    "require_human_approval_to_answer": "retired: an answer draft always waits for a human to approve it",
    "user_identity_aliases": "retired: derived from the overlay's operator registry",
    "trusted_issue_authors": "retired: no list of authors decides who is reviewed, merged or started",
    "gitlab_write_guard": "retired: never set; core's optional GitLab write guard was removed",
    "gitlab_read_token_pass_paths": "retired: no readers; GitLab reads use the token gitlab_token_pass_key routes to",
    "banned_terms_gate_enabled": "retired: no readers; this tree ships no banned-terms gate",
    "owner_ask_capture_gate_enabled": "retired: no readers; no hook captures the owner's messages",
    "expected_required_contexts": "retired: never set; required checks are read from the forge",
    "admission_load_brake_per_core": "retired: the load brake was removed; measured admission sizes the work",
    "admission_load_resume_per_core": "retired: the load brake was removed; measured admission sizes the work",
    "workspace_dir": "retired: worktrees go under ~/workspace/t3-workspaces/<overlay> and clones under ~/workspace",
    "clean_ignore": "retired: never set; no cleanup pass skips a branch by glob",
    "excluded_skills": "retired: never set; no skill is excluded by setting",
    "harness_skill_exclusions": "retired: never set; no harness skill is excluded by setting",
    "issue_intake_idle_hold_hours": (
        "retired: never set; intake holds while a started ticket has no next step, with no hours to set"
    ),
    "issue_intake_repos": "retired: intake claims from every repository the factory sees",
    "loops": "retired: loop schedules are the loop rows and seeds, never an override table",
    "target_branch": "retired: a ticket names its target branch; otherwise the repository default is used",
    "slack_user_id": "retired: a message with no requester goes to the admin channel",
    "slack_user_channel": "retired: the direct-message channel is opened when needed",
    "statusline_chain": "retired: the statusline renders its fixed segments; no chained scripts",
    "review_nag_reask_mention": "retired: the nag names the engaged reviewers, else the review group",
    "max_open_prs_per_repo_per_ticket": "retired: a fixed value in code, never tuned on a running box",
    "independent_reviewer_identities": "retired: the colleagues who count are the admins of the operator registry",
    "private_repos": "retired: a destination is private only when the forge's visibility says so",
    "peer_instances": "retired: there is one factory box, so no peer box is forwarded to",
    "contribute": "retired: contribute mode is gone; the factory edits its own checkout through tickets",
    "contribute_plugin_dir": "retired: contribute mode is gone; the factory edits its own checkout through tickets",
    "agent_route_paid_fallback": "retired: paid use is always allowed; agent_route_order orders the routes",
    "idle_stack_idle_minutes": "retired: the idle-stack reaper loop was removed",
    "idle_stack_e2e_recent_minutes": "retired: a fixed value in code, never tuned on a running box",
    "stale_stack_min_age_minutes": "retired: a fixed value in code, never tuned on a running box",
    "review_exempt_repos": "retired: a review request's channel is its repository's row in the overlay's table",
    "review_exempt_repos_count_toward_group_readiness": (
        "retired: every group member counts toward readiness; a factory-reviewed one is never posted"
    ),
    "banned_term_registry": "retired: no word list is configured; credential scanning needs none",
    "host_projection_generation": "retired: the control database is PostgreSQL, so no host projection is published",
    "dev_env_url": "retired: no reader; a merge request description names no environment URL",
    "gitlab_api_url": "retired: no reader; the forge API address is gitlab_url",
    "secret_manager_references": "retired: no reader; the secret store's registry names every secret",
    "team_channel_id": "retired: no reader; no message is posted to a team channel",
    "devops_thread_channel": "retired: the loop that read it was removed",
    "devops_thread_ts": "retired: the loop that read it was removed",
    "intake_projects": "retired: intake takes every issue assigned to the forge token's account, in any project",
    "intake_assignee": "retired: intake takes the issues assigned to the forge token's own account",
    "smoke_devops_ask_project": "retired: a stuck smoke run files a fix ticket in the factory's own repository only",
}


def config_key_hint(key: str) -> str:
    """Why *key* has no setting: renamed, retired, or never declared."""
    if replacement := RENAMED_CONFIG_SETTINGS.get(key):
        return f"renamed to {replacement}"
    return RETIRED_CONFIG_SETTINGS.get(key, "not a declared setting")
