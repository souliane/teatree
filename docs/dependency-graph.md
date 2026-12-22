# Module Dependency Graph

```mermaid
graph TD
    teatree.docs_refresh_batch --> teatree.quality & teatree.utils
    teatree.django_secret_key --> teatree.paths
    teatree.deploy_roles --> teatree.deploy_layout & teatree.setting_prefix
    teatree.deployment_mode --> teatree.deployment_mode_cli
    teatree.deployment_mode_cli --> teatree.deploy_roles
    teatree.visibility --> teatree.deployment_mode
    teatree.auto_tickets --> teatree.deployment_mode
    teatree.personal_actions --> teatree.core.colleague_actions & teatree.deployment_mode & teatree.utils
    teatree.deployment_mode_record --> teatree.config & teatree.deploy_roles & teatree.deployment_mode
    teatree.instance_packages --> teatree.utils
    teatree.paths --> teatree.generation & teatree.git_sha & teatree.mount_identity
    teatree.path_helpers --> teatree.generation & teatree.git_sha & teatree.paths
    teatree.forge_credentials --> teatree.utils
    teatree.project --> teatree.path_helpers & teatree.paths
    teatree.llm --> teatree.utils & teatree.deploy_layout
    teatree.account_headroom --> teatree.llm
    teatree.credential_config --> teatree.core.models & teatree.credential_health & teatree.credential_readings & teatree.credential_refresh & teatree.utils & teatree.account_headroom & teatree.llm
    teatree.credential_health --> teatree.core.models & teatree.credential_readings & teatree.utils & teatree.llm
    teatree.credential_recovery --> teatree.core.models & teatree.credential_config & teatree.credential_health & teatree.credential_readings & teatree.paid_gate & teatree.utils & teatree.llm
    teatree.routed_oauth --> teatree.core.models & teatree.account_headroom & teatree.credential_config
    teatree.paid_gate --> teatree.core.models & teatree.credential_config & teatree.credential_health & teatree.credential_refresh & teatree.account_headroom & teatree.llm
    teatree.credential_inventory --> teatree.credential_config & teatree.credential_health & teatree.credential_recovery & teatree.core.models & teatree.paid_gate & teatree.utils & teatree.llm
    teatree.credential_readings --> teatree.core.models & teatree.llm
    teatree.credential_refresh --> teatree.core.models & teatree.credential_readings & teatree.llm & teatree.utils
    teatree.token_report --> teatree.core.models & teatree.credential_config & teatree.credential_health & teatree.token_rows & teatree.llm & teatree.utils & teatree.account_headroom
    teatree.token_rows --> teatree.core.models & teatree.credential_config & teatree.llm
    teatree.config --> teatree.utils & teatree.path_helpers & teatree.types & teatree.paths & teatree.request_cache & teatree.utils.gitlab_project_path & teatree.visibility & teatree.deploy_roles
    teatree.utils --> teatree.utils.gitlab_project_path & teatree.path_helpers & teatree.paths & teatree.deploy_roles & teatree.deploy_layout & teatree.types
    teatree.utils.git_forge --> teatree.config & teatree.deploy_roles & teatree.utils
    teatree.utils.target_merge --> teatree.utils & teatree.utils.git_forge
    teatree.self_install --> teatree.utils
    teatree.hooks --> teatree.config & teatree.hooks._private_repo_entries & teatree.utils & teatree.forge_credentials & teatree.paths & teatree.quality & teatree.deploy_roles & teatree.utils.git_forge & teatree.hooks._shell_lexer
    teatree.hooks._shell_lexer --> teatree.hooks._shell_input & teatree.hooks._shell_word
    teatree.hooks._shell_word --> teatree.hooks._shell_ansi_c
    teatree.hooks._private_repo_entries --> teatree.utils
    teatree.skill_support --> teatree.provisioning & teatree.types & teatree.utils & teatree
    teatree.provisioning --> teatree.path_helpers & teatree.utils & teatree.harness_skills & teatree.project & teatree.generation & teatree.git_sha
    teatree.core --> teatree.auto_tickets & teatree.agents.claude_lane & teatree.core.intake.github_events & teatree.core.answering.card_authority & teatree.core.managers_admission & teatree.backends.types & teatree.backends.http_retry & teatree.backends.forge_pool & teatree.core.admission & teatree.core.admission_pressure & teatree.core.managers_inbound & teatree.core.modelkit & teatree.core.publishing.slack_blocks & teatree.core.owner_question_message & teatree.core.owner_dm.question_ticket & teatree.core.notify_targets & teatree.core.operator_auth.registered_slack_people & teatree.core.forge_url & teatree.core.models.errors & teatree.core.models & teatree.core.mode_resolution & teatree.core.managers_task_claim & teatree.core.managers_task_sweeps & teatree.loops.enable_verdict & teatree.core.schema_readiness & teatree.core.process_freshness & teatree.core.managers & teatree.core.managers_issue_match & teatree.core.loop_lease_manager & teatree.core.session_handover_manager & teatree.core.session_identity & teatree.loop.loop_cadences & teatree.loop.preset_resolution & teatree.core.telemetry & teatree.credential_inventory & teatree.core.factory.phase_task_mint & teatree.core.repair_loop & teatree.core.admission.generation_admission & teatree.loop.drain & teatree.loop.owner_identity & teatree.path_helpers & teatree.skill_support & teatree.utils & teatree.instance_id & teatree.docs_refresh_batch & teatree.forge_credentials & teatree.core.loop_lease_liveness & teatree.agents.data_fence & teatree.slack_mrkdwn & teatree.url_classify & teatree.slack_reactors & teatree.quality & teatree.generation & teatree.hooks._private_repo_entries & teatree.project & teatree.timeouts & teatree.core.claim_liveness & teatree.mount_identity & teatree.llm & teatree.core.colleague_actions & teatree.types & teatree.config & teatree.provisioning & teatree.git_sha & teatree.paths & teatree.request_cache & teatree.task_queues & teatree.on_behalf_gate & teatree & teatree.hooks & teatree.deploy_roles & teatree.deployment_mode & teatree.visibility & teatree.pickup_window & teatree.personal_actions & teatree.utils.exception_chain & teatree.utils.gitlab_project_path & teatree.label_match & teatree.core.factory.report & teatree.core.factory.health_signal & teatree.core.backend_protocols & teatree.core.evidence.forge_content & teatree.core.pr_message & teatree.core.cost & teatree.core.provision.provision_report & teatree.scan_signal & teatree.backends.pubsub & teatree.core.review.severity_words & teatree.core.operator_auth.dashboard_roles & teatree.utils.git_forge & teatree.utils.target_merge & teatree.hooks._shell_lexer & teatree.core.worktree.venue
    teatree.core.backend_protocols --> teatree.core.evidence.forge_content & teatree.core.modelkit & teatree.core.pr_message & teatree.types
    teatree.core.pr_message --> teatree.utils
    teatree.core.admission --> teatree.core.admission_pressure & teatree.core.managers_admission & teatree.core.managers_task_claim & teatree.core.modelkit & teatree.core.models & teatree.loops.enable_verdict & teatree.core.admission.generation_admission & teatree.utils & teatree.request_cache & teatree.config & teatree.paths & teatree.deploy_roles & teatree.core.admission.claim_schema_skew
    teatree.core.factory.queue_stall --> teatree.core.models & teatree.core.modelkit
    teatree.core.factory.report --> teatree.core.factory.health_signal & teatree.core.modelkit & teatree.paths & teatree.core.factory.event_scrub
    teatree.core.modelkit --> teatree.failure_signatures & teatree.types & teatree.config & teatree.utils & teatree.llm & teatree.db.postgres & teatree.git_sha & teatree.utils.gitlab_project_path & teatree.hooks._shell_lexer
    teatree.core.owner_question_message --> teatree.core.modelkit & teatree.core.models & teatree.core.publishing.slack_blocks & teatree.types & teatree.core.backend_protocols
    teatree.core.publishing.slack_blocks --> teatree.types
    teatree.core.telemetry --> teatree.config & teatree.core.modelkit & teatree.utils & teatree.core.factory.report & teatree.loop.self_improve.detector_report & teatree.core.admission_pressure
    teatree.core.forge_url --> teatree.utils
    teatree.core.session_identity --> teatree.utils
    teatree.core.session_handover_manager --> teatree.core.session_identity
    teatree.core.loop_lease_liveness --> teatree.utils
    teatree.core.claim_liveness --> teatree.core.loop_lease_liveness & teatree.utils
    teatree.core.loop_lease_manager --> teatree.core.loop_lease_liveness
    teatree.core.managers_admission --> teatree.core.managers_task_claim & teatree.core.modelkit & teatree.types
    teatree.core.managers_task_claim --> teatree.core.modelkit & teatree.core.admission.generation_admission & teatree.request_cache & teatree.config & teatree.core.claim_liveness & teatree.generation & teatree.core.admission.claim_schema_skew
    teatree.core.admission.claim_schema_skew --> teatree.core.schema_readiness & teatree.utils & teatree.core.process_freshness
    teatree.core.admission.generation_admission --> teatree.core.modelkit & teatree.generation
    teatree.core.managers_task_sweeps --> teatree.core.managers_task_claim & teatree.core.modelkit & teatree.core.repair_loop & teatree.core.claim_liveness & teatree.utils
    teatree.core.managers_inbound --> teatree.core.intake.github_events & teatree.utils
    teatree.core.managers_issue_match --> teatree.core.modelkit & teatree.utils
    teatree.core.managers_phase_cadence --> teatree.core.modelkit
    teatree.core.managers_session --> teatree.core.managers_overlay
    teatree.core.process_freshness --> teatree.utils & teatree.paths & teatree.core.loop_lease_liveness & teatree.deploy_roles
    teatree.core.managers --> teatree.core.session_handover_manager & teatree.core.admission.generation_admission & teatree.core.modelkit & teatree.core.loop_lease_manager & teatree.core.managers_admission & teatree.core.managers_inbound & teatree.core.managers_issue_match & teatree.core.managers_overlay & teatree.core.managers_phase_cadence & teatree.core.managers_session & teatree.core.managers_task_claim & teatree.core.managers_task_sweeps & teatree.core.loop_lease_liveness & teatree.utils
    teatree.core.models --> teatree.core.forge_url & teatree.core.intake.github_events & teatree.core.modelkit & teatree.core.managers & teatree.core.managers_task_claim & teatree.core.models.errors & teatree.core.repair_loop & teatree.core.session_identity & teatree.core.telemetry & teatree.config & teatree.verification & teatree.hooks & teatree.instance_id & teatree.account_headroom & teatree.llm & teatree.generation & teatree.path_helpers & teatree.paths & teatree.core.colleague_actions & teatree.core.claim_liveness & teatree.agents.data_fence & teatree.url_classify & teatree.git_sha & teatree.types & teatree.quality & teatree.utils & teatree.deployment_mode & teatree.deployment_mode_record & teatree.personal_actions & teatree.request_cache & teatree.utils.gitlab_project_path & teatree.core.factory.report & teatree.core.session_handover_manager & teatree.core.provision.provision_report & teatree.core.cost & teatree.core.factory.health_signal & teatree.docs_refresh_batch & teatree.core.review.severity_words & teatree.core.operator_auth.dashboard_roles & teatree.utils.target_merge & teatree.core.worktree.venue
    teatree.mcp --> teatree.core.backend_protocols & teatree.generation & teatree.core.telemetry & teatree.utils & teatree.core.notify_targets & teatree.types & teatree.core.answering.card_authority & teatree.agents & teatree.config & teatree.core.models & teatree.loop.owner_card_answer & teatree.core & teatree.url_classify & teatree.core.modelkit & teatree.backends.types & teatree.mcp.mcp_tool_errors & teatree.deployment_mode & teatree.utils.git_forge & teatree.loop.question_binding_outcomes & teatree.utils.gitlab_project_path
    teatree.agents --> teatree.url_classify & teatree.deploy_roles & teatree.generation & teatree.token_report & teatree.core & teatree.core.admission & teatree.core.modelkit & teatree.core.models & teatree.core.managers_task_claim & teatree.core.telemetry & teatree.credential_config & teatree.credential_health & teatree.credential_inventory & teatree.credential_recovery & teatree.paid_gate & teatree.config & teatree.utils & teatree.types & teatree.paths & teatree.git_sha & teatree.quality & teatree.generation & teatree.core.claim_liveness & teatree.llm & teatree.failure_signatures & teatree.hooks & teatree.skill_support & teatree.agents.data_fence & teatree.core.factory.health_signal & teatree.core.backend_protocols & teatree.core.cost & teatree.utils.git_forge & teatree.hooks._shell_lexer & teatree.request_cache & teatree.routed_oauth
    teatree.dash --> teatree.generation & teatree.core.answering.card_authority & teatree.loop.owner_card_answer & teatree.core.models & teatree.core.telemetry & teatree.skill_support & teatree.core.mode_resolution & teatree.loops & teatree.utils & teatree.config & teatree.url_classify & teatree.harness_skills & teatree.loops.enable_verdict & teatree.core.models.errors & teatree.provisioning & teatree.core.forge_url & teatree.path_helpers & teatree.request_cache & teatree.core.modelkit & teatree.core & teatree.core.colleague_actions & teatree.credential_inventory & teatree.deployment_mode & teatree.token_report & teatree.token_rows & teatree.core.factory.report & teatree.core.cost & teatree.core.operator_auth.dashboard_roles & teatree.deploy_roles & teatree.loop.question_binding_outcomes & teatree.types & teatree.core.owner_question_message & teatree.loop.owner_grant_recorder
    teatree.backends --> teatree.core.colleague_actions & teatree.core.pr_message & teatree.core.backend_protocols & teatree.core.models & teatree.generation & teatree.core & teatree.backends.http_retry & teatree.backends.github & teatree.backends.gitlab & teatree.backends.slack & teatree.core.mode_resolution & teatree.utils & teatree.llm & teatree.types & teatree.url_classify & teatree.visibility & teatree.config
    teatree.backends.pubsub --> teatree.backends.http_retry & teatree.types
    teatree.backends.forge_pool --> teatree.utils
    teatree.backends.slack --> teatree.core.backend_protocols & teatree.generation & teatree.core & teatree.core.models & teatree.core.publishing.slack_blocks & teatree.backends.http_retry & teatree.slack_reactors & teatree.utils & teatree.url_classify & teatree.paths & teatree.types
    teatree.backends.github.api --> teatree.config & teatree.backends.forge_pool & teatree.core & teatree.utils & teatree.types & teatree.backends.github.call_failure & teatree.backends.github.issue_refs & teatree.backends.github.read_targets
    teatree.backends.github.call_failure --> teatree.utils
    teatree.backends.github.issue_refs --> teatree.utils
    teatree.backends.github.read_targets --> teatree.utils & teatree.config & teatree.types
    teatree.backends.github.reads --> teatree.backends.errors & teatree.backends.github.api & teatree.utils & teatree.types & teatree.backends.github.call_failure & teatree.backends.github.issue_refs
    teatree.backends.github --> teatree.core.pr_message & teatree.core.backend_protocols & teatree.core.evidence.forge_content & teatree.core.intake.github_events & teatree.backends.github.api & teatree.backends.github.reads & teatree.backends.types & teatree.backends.review_requests & teatree.core & teatree.utils & teatree.types & teatree.hooks & teatree.core.modelkit & teatree.backends.github.issue_refs & teatree.backends.github.call_failure
    teatree.backends.gitlab.reads --> teatree.types & teatree.utils.gitlab_project_path
    teatree.backends.gitlab --> teatree.core.backend_protocols & teatree.core.evidence.forge_content & teatree.core.pr_message & teatree.backends.gitlab.reads & teatree.core & teatree.core.models & teatree.backends.errors & teatree.backends.types & teatree.backends.http_retry & teatree.backends.forge_pool & teatree.backends.slack & teatree.llm & teatree.forge_credentials & teatree.backends.review_requests & teatree.utils & teatree.types & teatree.url_classify & teatree.config & teatree.auto_tickets & teatree.core.modelkit & teatree.utils.gitlab_project_path
    teatree.cli --> teatree.core.backend_protocols & teatree.cli.eval & teatree.outbound_claim & teatree.hooks & teatree.core & teatree.instance_id & teatree.types & teatree.utils & teatree.url_classify & teatree.backends.slack & teatree.loop.question_click & teatree.quality & teatree.claude_sessions & teatree.loop.scanners & teatree.core.models & teatree.agents & teatree.core.factory.queue_stall & teatree.backends & teatree.harness_skills & teatree.path_helpers & teatree.core.telemetry & teatree.loop.statusline & teatree.core.publishing.slack_blocks & teatree.backends.forge_pool & teatree.on_behalf_gate & teatree.provisioning & teatree.loops & teatree.mcp & teatree.loop & teatree & teatree.loop.session_identity & teatree.loop.preset_resolution & teatree.backends.gitlab & teatree.browser & teatree.memory_audit & teatree.git_sha & teatree.eval & teatree.skill_support & teatree.loops.enable_verdict & teatree.core.admission & teatree.config & teatree.generation & teatree.self_install & teatree.paths & teatree.messaging & teatree.loop.owner_identity & teatree.core.modelkit & teatree.llm & teatree.loop.drain & teatree.deploy_roles & teatree.admin_gunicorn & teatree.backends.github & teatree.backends.github.api & teatree.forge_credentials & teatree.db.postgres & teatree.core.cost & teatree.core.operator_auth.dashboard_roles & teatree.utils.gitlab_project_path & teatree.hooks._shell_lexer & teatree.setting_prefix & teatree.core.worktree.venue
    teatree.cli.eval --> teatree.cli._format_opts & teatree.utils & teatree.core & teatree.llm & teatree.core.models & teatree.agents & teatree.config & teatree.eval & teatree.claude_sessions & teatree.core.cost
    teatree.eval --> teatree.generation & teatree.agents & teatree.core & teatree.claude_sessions & teatree.core.modelkit & teatree.llm & teatree.core.models & teatree.core.repair_loop & teatree.pricing & teatree.hooks & teatree.types & teatree.credential_config & teatree.backends.gitlab & teatree.quality & teatree.paths & teatree.utils & teatree.config & teatree.core.cost & teatree.hooks._shell_lexer
    teatree.core.management --> teatree.utils.git_forge & teatree.core.admission & teatree.agents.claude_lane & teatree.on_behalf_gate & teatree.loop.drain & teatree.loop.statusline & teatree.loop.scanners & teatree.core.models & teatree.quality & teatree.core.modelkit & teatree.core.forge_url & teatree.backends & teatree.core.notify_targets & teatree.token_report & teatree.core.models.errors & teatree.loop.dispatch_gates & teatree.loops & teatree.types & teatree.core.managers_task_claim & teatree.agents & teatree.eval & teatree.backends.errors & teatree.loop.self_improve & teatree.loops.enable_verdict & teatree.loop.owner_card_answer & teatree.project & teatree.backends.slack & teatree.url_classify & teatree.credential_config & teatree.paths & teatree.core.mode_resolution & teatree.loop.session_identity & teatree.core.publishing.slack_blocks & teatree.visual_qa & teatree.loop.review_request_tracker & teatree.generation & teatree.loop.loop_cadences & teatree.loop.preset_resolution & teatree.core & teatree.credential_inventory & teatree.core.loop_lease_manager & teatree.core.colleague_actions & teatree.loop & teatree.loops.dream.pass_config & teatree.utils & teatree.core.session_identity & teatree.core.repair_loop & teatree.path_helpers & teatree.loop.slack_answer & teatree.git_sha & teatree.core.managers_phase_cadence & teatree.config & teatree.core.managers_admission & teatree.messaging & teatree.visibility & teatree.core.factory.report & teatree.core.backend_protocols & teatree.core.cost & teatree.core.provision.provision_report & teatree.hooks._shell_lexer
    teatree.loop --> teatree.loop.issue_intake_build & teatree.agents.data_fence & teatree.core.repair_loop & teatree.task_queues & teatree.core.loop_lease_manager & teatree.core & teatree.standing_directives_cache & teatree.core.factory.phase_task_mint & teatree.loop.scanners & teatree.core.managers & teatree.backends.gitlab & teatree.backends.github & teatree.loops.enable_verdict & teatree.loop.pr_ticket_index & teatree.loop.dispatch & teatree.core.forge_url & teatree.loop.session_identity & teatree.core.claim_liveness & teatree.core.admission & teatree.core.modelkit & teatree.agents & teatree.skill_support & teatree.loop.dispatch_tables & teatree.loop.review_done_reactions & teatree.core.mode_resolution & teatree.forge_credentials & teatree.git_sha & teatree.types & teatree.loop.inbound_reading & teatree.core.models.errors & teatree.core.owner_dm.question_ticket & teatree.loop.dispatch_gates & teatree.loops.dream.transcript_sweep & teatree.core.managers_task_claim & teatree.core.managers_admission & teatree.paths & teatree.core.colleague_actions & teatree.backends & teatree.config & teatree.core.telemetry & teatree.utils & teatree.loop.question_binding & teatree.loop.rendering & teatree.loop.review_claim_signals & teatree.llm & teatree.loop.statusline & teatree.core.answering.appliers & teatree.core.models & teatree.messaging & teatree.loop.drain & teatree.request_cache & teatree.deploy_roles & teatree.auto_tickets & teatree.backends.slack & teatree.deployment_mode & teatree.core.factory.report & teatree.core.backend_protocols & teatree.loop.loop_state_db
    teatree.loop.statusline_render --> teatree.loop.statusline_palette
    teatree.loop.session_identity --> teatree.core.session_identity
    teatree.db.postgres --> teatree.config
    teatree.agents.data_fence --> teatree.utils
    teatree.loop.owned_urls_hook --> teatree.utils
    teatree.loop.owner_grant_recorder --> teatree.agents & teatree.core & teatree.core.models & teatree.loop.owner_identity & teatree.loop.question_binding_outcomes & teatree.core.modelkit & teatree.hooks & teatree.types & teatree.core.backend_protocols
    teatree.loops.dream.transcript_retention --> teatree.loops.dream.transcript_files & teatree.core.models
    teatree.loops.dream.transcript_sweep --> teatree.core & teatree.loops.dream.transcript_files & teatree.loops.dream.transcript_retention
    teatree.loop.issue_intake_build --> teatree.backends.gitlab & teatree.core & teatree.core.backend_protocols & teatree.loop.scanners & teatree.utils
    teatree.loop.inbound_reading --> teatree.agents & teatree.loop.inbound_classifier
    teatree.loop.owner_card_composer --> teatree.core.answering.appliers & teatree.core.modelkit & teatree.core.models & teatree.llm
    teatree.loop.owner_card_hold --> teatree.agents.data_fence & teatree.core & teatree.core.modelkit & teatree.core.models & teatree.core.models.errors & teatree.core.owner_dm.question_ticket & teatree.loop.owner_card_composer
    teatree.loop.question_binding --> teatree.core & teatree.core.answering.appliers & teatree.core.answering.card_authority & teatree.core.models & teatree.core.notify_targets & teatree.core.owner_question_message & teatree.loop.inbound_reading & teatree.loop.owner_grant_recorder & teatree.loop.owner_identity & teatree.loop.question_binding_outcomes & teatree.utils & teatree.types & teatree.core.backend_protocols
    teatree.loop.question_click --> teatree.core & teatree.core.admission & teatree.core.managers_task_claim & teatree.core.mode_resolution & teatree.core.modelkit & teatree.core.models & teatree.core.notify_targets & teatree.core.owner_question_message & teatree.loop.owner_identity & teatree.loop.question_binding & teatree.loop.question_binding_outcomes & teatree.loop.question_tap & teatree.utils & teatree.types & teatree.core.backend_protocols
    teatree.loop.owner_card_answer --> teatree.core & teatree.core.answering.card_authority & teatree.core.models & teatree.core.notify_targets & teatree.core.session_identity & teatree.loop.question_binding & teatree.loop.question_binding_outcomes
    teatree.loop.question_tap --> teatree.core & teatree.core.models & teatree.core.owner_question_message
    teatree.loop.question_binding_outcomes --> teatree.core.models
    teatree.loop.owner_identity --> teatree.core.operator_auth.registered_slack_people & teatree.utils & teatree.types
    teatree.core.operator_auth.registered_slack_people --> teatree.core.models
    teatree.core.answering.card_authority --> teatree.core.modelkit & teatree.core.models & teatree.core.notify_targets & teatree.types
    teatree.core.answering.appliers --> teatree.core.modelkit & teatree.core.models & teatree.utils & teatree.types
    teatree.core.notify_targets --> teatree.core.models & teatree.core.owner_dm.question_ticket & teatree.core.operator_auth.registered_slack_people & teatree.utils & teatree.config & teatree.types & teatree.core.backend_protocols
    teatree.core.owner_dm.question_ticket --> teatree.core.modelkit & teatree.core.models & teatree.utils
    teatree.loop.loop_scoping --> teatree.core.loop_lease_manager & teatree.loop.session_identity & teatree.core.models
    teatree.loop.statusline_loop_chunks --> teatree.loop.loop_scoping & teatree.loop.statusline_palette
    teatree.loop.drain --> teatree.core.models & teatree.config & teatree.core.claim_liveness & teatree.generation
    teatree.loop.statusline_loops --> teatree.core & teatree.loop.drain & teatree.loop.loop_cadences & teatree.loop.loop_scoping & teatree.loop.session_identity & teatree.loop.statusline_loop_chunks & teatree.loop.statusline_palette & teatree.loop.statusline_grants & teatree.config & teatree.core.managers & teatree.core.models
    teatree.loop.statusline --> teatree.loop.statusline_loops & teatree.loop.statusline_render
    teatree.loop.review_request_tracker --> teatree.core.models & teatree.utils
    teatree.loop.dispatch_tables --> teatree.core.modelkit
    teatree.loop.pr_ticket_index --> teatree.loop.dispatch_tables & teatree.utils & teatree.core.models
    teatree.loop.review_claim_signals --> teatree.core.models & teatree.loop.loop_state_db & teatree.types & teatree.scan_signal & teatree.core.backend_protocols
    teatree.loop.review_done_reactions --> teatree.core & teatree.loop.review_claim_signals & teatree.loop.review_request_tracker & teatree.core.colleague_actions & teatree.utils & teatree.types & teatree.core.backend_protocols
    teatree.loop.loop_state_db --> teatree.core.models & teatree.request_cache
    teatree.loops.enable_verdict --> teatree.core.mode_resolution & teatree.core.models & teatree.loop.loop_state_db & teatree.request_cache
    teatree.core.mode_resolution --> teatree.core.models & teatree.loop.preset_resolution & teatree.core.session_identity & teatree.request_cache & teatree.core.colleague_actions & teatree.personal_actions
    teatree.core.factory.phase_task_mint --> teatree.core.models
    teatree.loop.preset_resolution --> teatree.core.models & teatree.core.modelkit & teatree.request_cache
    teatree.loop.scanners --> teatree.agents & teatree.core.intake.github_events & teatree.generation & teatree.token_report & teatree.loop.ticket_steer & teatree.core.forge_url & teatree.loop.inbound_reading & teatree.loop.question_binding & teatree.loop.owner_identity & teatree.core & teatree.core.modelkit & teatree.core.models & teatree.core.models.errors & teatree.backends & teatree.backends.errors & teatree.backends.gitlab & teatree.backends.github & teatree.backends.slack & teatree.loop.url_specificity & teatree.loop.review_claim_signals & teatree.loop.review_done_reactions & teatree.loop.review_request_tracker & teatree.loop.pr_ticket_index & teatree.loop.inbound_reading & teatree.loop.owner_grant_recorder & teatree.on_behalf_gate & teatree.slack_mrkdwn & teatree.dream_constants & teatree.config & teatree.forge_credentials & teatree.instance_id & teatree.agents.data_fence & teatree.utils & teatree.url_classify & teatree.core.colleague_actions & teatree.quality & teatree.docs_refresh_batch & teatree.loop.owned_urls_hook & teatree.skill_support & teatree.types & teatree.visibility & teatree.auto_tickets & teatree.pickup_window & teatree.core.factory.health_signal & teatree.core.factory.report & teatree.core.backend_protocols & teatree.core.evidence.forge_content & teatree.scan_signal & teatree.backends.pubsub & teatree.core.factory.phase_task_mint
    teatree.loop.dispatch_reducer --> teatree.core.modelkit & teatree.loop.scanners & teatree.loop.dispatch_tables & teatree.url_classify
    teatree.loop.dispatch_gates --> teatree.core.models & teatree.core.modelkit & teatree.backends & teatree.loop.scanners & teatree.loop.dispatch_tables & teatree.loop.dispatch_reducer & teatree.loop.review_claim_signals
    teatree.loop.dispatch --> teatree.loop.scanners & teatree.loop.dispatch_tables & teatree.loop.dispatch_reducer & teatree.loop.dispatch_gates
    teatree.loop.self_improve.detector_report --> teatree.scan_signal
    teatree.loop.self_improve --> teatree.core & teatree.core.admission & teatree.core.factory.queue_stall & teatree.core.models & teatree.loop.scanners & teatree.loop.statusline_render & teatree.core.telemetry & teatree.core.modelkit & teatree.core.repair_loop & teatree.llm & teatree.utils & teatree.config & teatree.agents.data_fence & teatree.core.loop_lease_liveness & teatree.deployment_mode & teatree.core.factory.report & teatree.loop.self_improve.detector_report & teatree.core.backend_protocols
    teatree.loop.rendering_items --> teatree.url_classify
    teatree.loop.rendering_dms --> teatree.loop.dispatch
    teatree.loop.rendering_classification --> teatree.loop.dispatch & teatree.loop.rendering_dms & teatree.loop.rendering_items & teatree.loop.statusline
    teatree.loop.rendering_permalinks --> teatree.loop.dispatch & teatree.loop.rendering_classification & teatree.utils & teatree.core.models
    teatree.loop.rendering_zones --> teatree.loop.rendering_classification & teatree.loop.rendering_dms & teatree.loop.rendering_items & teatree.loop.statusline & teatree.loop.statusline_render & teatree.url_classify
    teatree.loop.rendering --> teatree.core & teatree.core.models & teatree.loop.dispatch & teatree.loop.pr_ticket_index & teatree.loop.statusline & teatree.loop.rendering_classification & teatree.loop.rendering_items & teatree.loop.rendering_permalinks & teatree.loop.rendering_zones & teatree.utils & teatree.core.cost
    teatree.loop.ticket_steer --> teatree.agents & teatree.core.models
    teatree.loop.slack_answer --> teatree.loop.ticket_steer & teatree.core.modelkit & teatree.core.admission & teatree.core.managers_admission & teatree.core.managers_issue_match & teatree.loop.inbound_reading & teatree.loop.inbound_classifier & teatree.loop.question_binding & teatree.loop.owner_identity & teatree.agents & teatree.backends.slack & teatree.core & teatree.core.models & teatree.loop.inbound_classifier & teatree.loop.inbound_reading & teatree.loop.self_improve & teatree.loop.statusline & teatree.url_classify & teatree.utils & teatree.agents.data_fence & teatree.llm & teatree.types & teatree.core.factory.health_signal & teatree.core.backend_protocols & teatree.loop.owner_grant_recorder & teatree.credential_inventory
    teatree.loops --> teatree.loop & teatree.loops.slack_catchup_job & teatree.loop.dispatch & teatree.core.colleague_actions & teatree.hooks & teatree.loop.scanners & teatree.core.managers & teatree.dream_constants & teatree.core.models & teatree.eval & teatree.core.loop_lease_manager & teatree.loop.statusline_loops & teatree.types & teatree.loop.loop_cadences & teatree.config & teatree.loops.dream.transcript_retention & teatree.core.managers_task_claim & teatree.core.modelkit & teatree.core.admission_pressure & teatree.core.admission.generation_admission & teatree.agents & teatree.utils & teatree.loop.preset_resolution & teatree.loops.dream.pass_config & teatree.core.session_identity & teatree.core.forge_url & teatree.core.managers_admission & teatree.backends & teatree.credential_recovery & teatree.paths & teatree.task_queues & teatree.memory_audit & teatree.request_cache & teatree.core.loop_lease_liveness & teatree.loop.dispatch_tables & teatree.core.mode_resolution & teatree.path_helpers & teatree.core.models.errors & teatree.skill_support & teatree.loop.slack_answer & teatree.loop.statusline & teatree.paid_gate & teatree.core.claim_liveness & teatree.loop.self_improve & teatree.core & teatree.loops.enable_verdict & teatree.backends.slack & teatree.loops.dream.transcript_files & teatree.core.answering.appliers & teatree.deployment_mode & teatree.loop.owner_identity & teatree.visibility & teatree.auto_tickets & teatree.core.factory.report & teatree.core.factory.health_signal & teatree.core.backend_protocols & teatree.core.admission & teatree.credential_inventory & teatree.personal_actions
    teatree.loops.slack_catchup_job --> teatree.slack_catchup & teatree.core.notify_targets & teatree.loop.scanners & teatree.types & teatree.paths & teatree.core & teatree.backends.slack & teatree.loop.owner_identity
    teatree.slack_catchup --> teatree.backends.slack & teatree.types
    teatree.browser --> teatree.path_helpers & teatree.utils & teatree.core.loop_lease_liveness
    teatree.visual_qa --> teatree.browser & teatree.visual_qa_server & teatree.utils & teatree.core & teatree.types
    teatree.visual_qa_server --> teatree.config & teatree.types & teatree.utils
    teatree.messaging --> teatree.core.backend_protocols & teatree.core & teatree.core.modelkit & teatree.core.models
    teatree.outbound_claim --> teatree.core.models & teatree.core.session_identity & teatree.utils
    teatree.slack_reactors --> teatree.types
    teatree.settings --> teatree.config & teatree.paths & teatree.task_queues & teatree.operators.sign_in_backend & teatree.seam_default.overlay_settings & teatree.django_secret_key & teatree.core.factory.report
    teatree.cli_reference --> teatree.cli
    teatree.standing_directives_cache --> teatree.paths
    teatree.url_classify --> teatree.utils
    teatree.quality --> teatree.paths & teatree.utils & teatree.visibility & teatree.hooks._shell_lexer
    browser --> teatree.cli & teatree.config & teatree.core.management & teatree.browser & teatree.core.models & teatree.visual_qa & teatree.types & teatree.core & teatree.visual_qa_server & teatree.utils
    dash --> teatree.dash & teatree.core.models & teatree & teatree.visual_qa_server & teatree.loops & teatree.core & teatree.provisioning & teatree.harness_skills & teatree.config & teatree.core.modelkit & teatree.ops.models & teatree.core.loop_lease_manager
    t3_bootstrap --> teatree.cli
    teatree --> teatree.project & teatree.utils
    teatree.urls --> teatree.core & teatree.operators.forge_sign_in & teatree.user_secrets
    teatree.wsgi --> teatree.deploy_roles & teatree.utils
    teatree.operators.active_operator --> teatree.operators.operator_link & teatree.core
    teatree.ops.admin --> teatree.ops.models & teatree.core
    teatree.agent_sandbox.kube_api --> teatree.core
    teatree.agent_sandbox --> teatree.generation & teatree.skill_support & teatree.session_guard.command_inventory & teatree.forge_client.forge_read & teatree.seam_default.repos & teatree.merge_gates.ci_head_pipeline & teatree.agent_sandbox.kube_api & teatree.paths & teatree.secret_store.secret_registry & teatree.seam_default.credentials & teatree.ticket_database & teatree.forge_identity.forge_auth & teatree.box_probe.box_probe_rows & teatree.utils.gitlab_project_path & teatree.secret_store.factory_secrets & teatree.forge_writer & teatree.forge_writer.rules & teatree.ops.models & teatree.cleanup_proof.live_remote & teatree.forge_identity & teatree.forge_identity.introspect & teatree.secret_store.pass_store & teatree.seam_default.overlay_settings & teatree.merge_gates.mandatory_e2e_ticket_repos & teatree.ticket_intake.factory_instance & teatree.approvals.authorizing_verdict & teatree.agents & teatree.mcp & teatree.utils & teatree.git_sha & teatree.config & teatree.hooks & teatree.backends.errors & teatree.core & teatree.quality & teatree.eval & teatree.core.models & teatree.core.modelkit & teatree.llm & teatree.core.forge_url & teatree.owner_asks.owner_ask_pointer & teatree.deploy_layout & teatree.deploy_roles & teatree.core.managers_admission & teatree.core.managers_task_claim & teatree.types & teatree.core.backend_protocols & teatree.utils.git_forge & teatree.seam_default.e2e_repo
    teatree.ops.apps --> teatree.box_probe.write_window_guard & teatree.core.modelkit & teatree.loops & teatree.ops.models & teatree.secret_store.secret_manager & teatree.utils
    teatree.smoke.connector_probes --> teatree.smoke.smoke_effect_checks & teatree.smoke.coordinator_probes & teatree.smoke.live_probes & teatree.smoke.worker_host_probes & teatree.smoke.worker_probes & teatree.smoke.mcp_access_probe & teatree.smoke.previous_run_probe & teatree.smoke.colleague_review_probe & teatree.smoke.smoke_scenario_checks & teatree.smoke.smoke_scenario_probes & teatree.loop
    teatree.smoke.slack_user_read --> teatree.seam_default.credentials & teatree.seam_default.registry & teatree.smoke.smoke_rubric & teatree.types & teatree.core
    teatree.approvals.authorizing_verdict --> teatree.core.models
    teatree.ticket_intake.backlog_handover --> teatree.seam_default.repos & teatree.seam_default.credentials & teatree.ticket_intake.factory_instance & teatree.ticket_intake.factory_presence & teatree.forge_writes.bot_authored_repos & teatree.forge_client.gitlab_issues & teatree.utils & teatree.core.models & teatree.core & teatree.visibility
    teatree.boot.agent_home --> teatree.cli & teatree.boot.init_step_limits & teatree.path_helpers & teatree.provisioning & teatree.config & teatree.core & teatree.llm & teatree.deploy_layout
    teatree.boot.boot_converge --> teatree.operators.first_admin & teatree.ops.models & teatree.box_probe.critical_workflows & teatree.boot.fleet_split & teatree.boot.agent_home & teatree.boot.init_step_limits & teatree.owner_asks.owner_ask_settings & teatree.boot.boot_model_lane & teatree.boot.commit_identity_boot & teatree.core.models & teatree.core.modelkit & teatree.config & teatree.boot.boot_identity_steps & teatree.deployment_mode
    teatree.boot.boot_identity_steps --> teatree.boot.commit_identity_boot & teatree.core
    teatree.box_probe.critical_workflows --> teatree.boot.boot_model_lane & teatree.box_probe.box_probe_rows & teatree.seam_default.credentials & teatree.box_probe.on_behalf_probe & teatree.owner_asks.owner_ask_settings & teatree.box_probe.owner_message_filing_probe & teatree.core & teatree.core.modelkit & teatree.core.models & teatree.core.notify_targets & teatree.config & teatree.loops.enable_verdict & teatree.loop.loop_state_db & teatree.credential_config & teatree.credential_inventory & teatree.utils
    teatree.boot.boot_model_lane --> teatree.credential_config & teatree.core.models & teatree.config & teatree.deploy_roles & teatree.secret_store.secret_manager & teatree.secret_store.secret_registry
    teatree.boot.commit_identity_boot --> teatree.seam_default.credentials & teatree.forge_identity & teatree.forge_identity.introspect & teatree.ops.models & teatree.operators.operator_handle & teatree.core.models & teatree.core & teatree.utils & teatree.deployment_mode
    teatree.box_probe.box_pressure_evidence --> teatree.loop.self_improve & teatree.utils
    teatree.box_probe.box_probe --> teatree.core.backend_protocols & teatree.box_probe.critical_workflows & teatree.box_probe.box_probe_model & teatree.box_probe.box_probe_rows & teatree.box_probe.box_probe_schema & teatree.box_probe.connector_preflight & teatree.seam_default.credentials & teatree.utils.exception_chain & teatree.forge_identity.forge_auth & teatree.forge_writer & teatree.box_probe.box_probe_work & teatree.box_probe.box_probe_followup & teatree.agent_sandbox & teatree.forge_identity & teatree.box_probe.box_probe_operators & teatree.utils & teatree.backends.http_retry & teatree.core & teatree.provisioning & teatree.loops & teatree.skill_support & teatree.backends & teatree.loops.enable_verdict & teatree.box_probe.box_probe_loops & teatree.box_probe.box_probe_secrets & teatree.box_probe.box_probe_mode
    teatree.box_probe.box_probe_work --> teatree.box_probe.box_probe_rows & teatree.owner_asks & teatree.started_tickets & teatree.core.models & teatree.seam_default.credentials & teatree.agents
    teatree.box_probe.box_probe_secrets --> teatree.box_probe.box_probe_rows & teatree.secret_store.secret_manager & teatree.credential_config & teatree.boot.boot_model_lane & teatree.utils
    teatree.box_probe.box_probe_followup --> teatree.core.backend_protocols & teatree.seam_default.credentials & teatree.box_probe.box_probe_rows & teatree.backends.http_retry & teatree.core & teatree.config
    teatree.box_probe.box_probe_model --> teatree.box_probe.box_probe_rows & teatree.seam_default.credentials & teatree.agents & teatree.utils & teatree.credential_config & teatree.llm & teatree.paid_gate & teatree.config & teatree.boot.boot_model_lane
    teatree.box_probe.box_probe_operators --> teatree.box_probe.box_probe_rows & teatree.operators.operator_link
    teatree.box_probe.box_probe_loops --> teatree.box_probe.box_probe_rows & teatree.box_probe.loop_drift & teatree.loops.enable_verdict & teatree.loops & teatree.ops.models
    teatree.box_probe.box_probe_mode --> teatree.box_probe.box_probe_rows & teatree.core & teatree.deployment_mode & teatree.loops.enable_verdict & teatree.seam_default.credentials & teatree.core.mode_resolution & teatree.forge_credentials
    teatree.box_probe.loop_drift --> teatree.core.models & teatree.loops.enable_verdict & teatree.loops & teatree.boot.fleet_split
    teatree.box_probe.box_names --> teatree.core.models & teatree.core & teatree.loops & teatree.config
    teatree.box_probe.box_probe_schema --> teatree.box_probe.box_names & teatree.box_probe.box_probe_rows & teatree.core.process_freshness & teatree.core.schema_readiness
    teatree.source_activity.job_reactions --> teatree.loop.scanners & teatree.core.models
    teatree.colleague_review.broadcast_links --> teatree.seam_default.credentials & teatree.url_classify & teatree.types & teatree.core.factory.health_signal & teatree.loop.scanners
    teatree.colleague_review.broadcast_ownership --> teatree.forge_client.trusted_forge & teatree.url_classify & teatree.core & teatree.loop.scanners
    teatree.session_guard.canary --> teatree.ops.models & teatree.core.modelkit & teatree.core.models & teatree.core
    teatree.cleanup_proof --> teatree.cleanup_proof.live_remote & teatree.core.models & teatree.utils & teatree.core & teatree.core.worktree.venue & teatree.config
    teatree.cleanup_proof.listing_cache --> teatree.paths
    teatree.merge_gates.ci_testing_evidence --> teatree.core.backend_protocols & teatree.merge_gates.ci_head_pipeline & teatree.seam_default.repos & teatree.merge_gates.mandatory_e2e_ticket_repos & teatree.core.modelkit & teatree.agents & teatree.backends.gitlab & teatree.core & teatree.utils & teatree.core.models
    teatree.cleanup_proof.live_remote --> teatree.cleanup_proof.listing_cache & teatree.utils
    teatree.brief_fencing.cold_review_result --> teatree.brief_fencing.untrusted_text & teatree.core.modelkit & teatree.core.models
    teatree.seam_default.playwright_pin --> teatree.config & teatree.utils
    teatree.seam_default.e2e_repo --> teatree.config & teatree.seam_default.repos
    teatree.seam_default.repos --> teatree.core & teatree.utils.gitlab_project_path & teatree.config & teatree.deployment_mode & teatree.utils
    teatree.box_probe.connector_preflight --> teatree.core
    teatree.ops.context_processors --> teatree.dash
    teatree.seam_default.credentials --> teatree.backends.github & teatree.secret_store.pass_store & teatree.seam_default.registry_keys & teatree.config & teatree.forge_credentials & teatree.core & teatree.utils
    teatree.merge_critic.critic_contract --> teatree.agent_sandbox & teatree.merge_gates.delta_carryover & teatree.forge_client.gitlab_merge_request & teatree.merge_critic.critic_lineage & teatree.brief_fencing.untrusted_text & teatree.core.models
    teatree.merge_critic.critic_first_run --> teatree.merge_gates.merge_gates & teatree.core.models & teatree.core & teatree.loop.scanners & teatree.core.modelkit
    teatree.merge_critic.critic_lineage --> teatree.merge_gates.merge_gates & teatree.core & teatree.utils & teatree.core.models
    teatree.merge_critic.critic_refusals --> teatree.merge_critic.critic_retry & teatree.core.models & teatree.core.modelkit
    teatree.merge_critic.critic_retry --> teatree.merge_gates.merge_gates & teatree.core.models
    teatree.merge_critic.critic_rounds --> teatree.merge_gates.merge_gates & teatree.ops.models & teatree.merge_critic.critic_refusals & teatree.core.models & teatree.core & teatree.core.modelkit & teatree.loop.scanners & teatree.merge_gates.followup_signal
    teatree.seam_default.declared_trunk --> teatree.seam_default.repos
    teatree.merge_gates.delta_carryover --> teatree.approvals.authorizing_verdict & teatree.core.models & teatree.types & teatree.core & teatree.utils
    teatree.session_guard.destination_proof --> teatree.session_guard.command_inventory & teatree.session_guard.shell_segments & teatree.session_guard.shell_argv & teatree.agents & teatree.utils
    teatree.credential_dispatch --> teatree.llm & teatree.credential_config & teatree.agents & teatree.utils & teatree.config
    teatree.merge_gates.e2e_need_assessor --> teatree.credential_dispatch & teatree.core & teatree.llm & teatree.agents & teatree.utils
    teatree.merge_gates.e2e_need_paths --> teatree.core & teatree.visual_qa & teatree.utils
    teatree.session_guard.embedded_programs --> teatree.session_guard.shell_segments & teatree.session_guard.command_inventory & teatree.session_guard.cli_launcher & teatree.session_guard.git_commands & teatree.agents
    teatree.forge_writes.factory_bot_authored --> teatree.config & teatree.utils
    teatree.started_tickets.factory_branch --> teatree.core.backend_protocols & teatree.config & teatree.core & teatree.utils & teatree.core.models & teatree.started_tickets.title_shape & teatree.forge_client.carried_branch_read & teatree.forge_writer.rules & teatree.agent_sandbox & teatree.utils.git_forge
    teatree.started_tickets.title_shape --> teatree.types
    teatree.ticket_intake.factory_instance --> teatree.seam_default.credentials & teatree.operators.operator_handle & teatree.secret_store.secret_registry & teatree.types & teatree.core & teatree.visibility & teatree.core.factory.health_signal & teatree.ops.models
    teatree.ticket_intake.instance_label_backfill --> teatree.ticket_intake.factory_instance & teatree.forge_writes.bot_authored_repos & teatree.forge_client.gitlab_issues & teatree.source_activity.actors & teatree.utils & teatree.types & teatree.core
    teatree.merge_gates.factory_mr_facts --> teatree.merge_gates.delta_carryover & teatree.forge_client.gitlab_merge_request & teatree.merge_gates.merge_gate_rows & teatree.merge_gates.merge_gates & teatree.merge_gates.resurrected_tests & teatree.merge_gates.work_in_flight & teatree.core.models & teatree.types & teatree.core & teatree.loop.scanners & teatree.utils & teatree.merge_gates.merge_e2e
    teatree.ticket_intake.factory_presence --> teatree.seam_default.credentials & teatree.ticket_intake.factory_instance & teatree.forge_client.gitlab_issues & teatree.forge_writes.factory_bot_authored & teatree.seam_default.repos & teatree.ticket_intake.intake_routing & teatree.ops.models & teatree.source_activity.actors & teatree.core & teatree.core.models & teatree.utils & teatree.loop.scanners & teatree.types & teatree.visibility & teatree.config
    teatree.secret_store.factory_secrets --> teatree.utils
    teatree.brief_fencing.fenced_briefs --> teatree.brief_fencing.untrusted_text & teatree.ops.models & teatree.core.models
    teatree.colleague_review.first_review_request --> teatree.core.colleague_actions & teatree.forge_client.gitlab_merge_request & teatree.seam_default.credentials & teatree.core.models & teatree.loop.scanners & teatree.core.modelkit & teatree.types & teatree.config & teatree.core.mode_resolution & teatree.core
    teatree.seam_default.followup_jobs --> teatree.owner_asks.planning_questions & teatree.owner_asks.coordinator_watch & teatree.merge_gates.own_mr_merge & teatree.approvals.owner_reviewer & teatree.colleague_review.review_rerequest & teatree.seam_default.credentials & teatree.merge_critic.critic_first_run & teatree.scorecard & teatree.smoke.smoke_followup & teatree.owner_asks & teatree.core & teatree.config & teatree.loop.scanners & teatree.seam_default.repos
    teatree.forge_identity.confirmed_read --> teatree.utils
    teatree.forge_identity.forge_auth --> teatree.seam_default.credentials & teatree.forge_identity.confirmed_read & teatree.utils
    teatree.forge_client.forge_branch_index --> teatree.core.backend_protocols & teatree.utils & teatree.core
    teatree.forge_identity --> teatree.hooks & teatree.config & teatree.core.models & teatree.forge_identity.introspection & teatree.ops.models & teatree.operators.operator_handle & teatree.forge_writes.request & teatree.seam_default.credentials & teatree.box_probe.box_probe_rows & teatree.forge_writer & teatree.forge_writes.bot_authored_repos & teatree.forge_writes & teatree.forge_writer.gitlab_write_routing & teatree.forge_identity.deployed_role & teatree.utils.gitlab_project_path & teatree.forge_identity.agreements & teatree.secret_store.factory_secrets & teatree.forge_identity.introspect & teatree.forge_identity.entries & teatree.secret_store.secret_value & teatree.utils & teatree.failure_signatures & teatree.core.session_identity & teatree.core & teatree.deploy_roles & teatree.deployment_mode
    teatree.forge_identity.agreements --> teatree.utils.gitlab_project_path & teatree.seam_default.registry
    teatree.forge_identity.expected_levels --> teatree.forge_writer.rules & teatree.forge_writes.bot_authored_repos
    teatree.forge_identity.introspect --> teatree.forge_client.pool & teatree.seam_default.overlay_settings
    teatree.forge_identity.introspect_github --> teatree.forge_client.pool & teatree.forge_identity.introspect & teatree.types & teatree.utils
    teatree.forge_identity.introspection --> teatree.forge_identity.introspect & teatree.forge_identity.introspect_github
    teatree.forge_client.carried_branch_read --> teatree.core.backend_protocols & teatree.forge_client.trusted_forge & teatree.core & teatree.utils & teatree.utils.gitlab_project_path & teatree.backends.gitlab
    teatree.forge_client.forge_merged_lookup --> teatree.core.backend_protocols & teatree.forge_client.trusted_forge & teatree.core & teatree.utils & teatree.backends.gitlab
    teatree.forge_client.pool --> teatree.backends.http_retry
    teatree.forge_identity.forge_read_login --> teatree.forge_identity.forge_auth & teatree.ops.models & teatree.forge_client.pool & teatree.forge_identity.agreements & teatree.forge_identity.introspect & teatree.utils
    teatree.operators.forge_sign_in --> teatree.core
    teatree.forge_writer.rules --> teatree.forge_writes.routes & teatree.utils.gitlab_project_path & teatree.utils & teatree.hooks & teatree.config & teatree.hooks._shell_lexer
    teatree.webhook_receiver --> teatree.backends.gitlab & teatree.core & teatree.core.intake.github_events & teatree.core.models & teatree.secret_store.factory_secrets & teatree.secret_store.secret_label & teatree.secret_store.secret_registry & teatree.types & teatree.utils
    teatree.forge_writer --> teatree.core.backend_protocols & teatree.core.pr_message & teatree.backends.github & teatree.deployment_mode & teatree.backends.github.api & teatree.forge_identity.introspect_github & teatree.forge_writes.routes & teatree.secret_store.secret_registry & teatree.forge_writes.log_text & teatree.forge_writer.rules & teatree.box_probe.box_probe_rows & teatree.seam_default.credentials & teatree.secret_store.factory_secrets & teatree.forge_writes.quick_actions & teatree.utils.gitlab_project_path & teatree.ops.models & teatree.forge_client.pool & teatree.forge_writes.bot_authored_repos & teatree.forge_identity.introspect & teatree.forge_identity.entries & teatree.forge_identity.expected_levels & teatree.forge_client.gitlab_merge_request & teatree.source_activity.actors & teatree.secret_store.secret_value & teatree.core.session_identity & teatree.core & teatree.backends.slack & teatree.types & teatree.git_sha & teatree.backends.gitlab & teatree.utils & teatree.core.models & teatree.deploy_layout & teatree.config
    teatree.forge_writes --> teatree.core.backend_protocols & teatree.forge_writer & teatree.core.intake.github_events & teatree.utils & teatree.forge_writes.routes & teatree.seam_default.credentials & teatree.forge_writes.log_text & teatree.forge_writes.quick_actions & teatree.forge_writes.request & teatree.utils.gitlab_project_path & teatree.ops.models & teatree.seam_default.overlay_settings & teatree.core.models & teatree.core & teatree.visibility & teatree.config & teatree.backends.github.api
    teatree.forge_writes.bot_authored_repos --> teatree.config
    teatree.forge_writes.glab --> teatree.forge_writes.guard & teatree.utils & teatree.backends.gitlab & teatree.forge_identity
    teatree.forge_writes.guard --> teatree.core.backend_protocols & teatree.forge_writer & teatree.utils & teatree.utils.gitlab_project_path & teatree.forge_writes.routes & teatree.ops.models & teatree.forge_identity & teatree.forge_writer.rules & teatree.forge_writes & teatree.forge_writes.bot_authored_repos & teatree.forge_writes.person_lane & teatree.forge_writes.request & teatree.core.session_identity & teatree.core & teatree.types & teatree.config
    teatree.forge_writes.person_lane --> teatree.forge_identity & teatree.forge_writer & teatree.forge_writes.request & teatree.utils
    teatree.forge_writes.receipts --> teatree.ops.models & teatree.forge_writes.guard & teatree.forge_writes & teatree.utils
    teatree.forge_writes.request --> teatree.utils
    teatree.forge_writes.routes --> teatree.config & teatree.utils
    teatree.forge_client.gitlab_client --> teatree.seam_default.credentials & teatree.forge_client.pool & teatree.utils
    teatree.forge_client.gitlab_issues --> teatree.forge_client.gitlab_client & teatree.forge_writes.guard & teatree.utils & teatree.core & teatree.forge_identity
    teatree.forge_client.gitlab_merge_request --> teatree.forge_client.trusted_forge & teatree.source_activity.actors & teatree.types & teatree.forge_credentials & teatree.backends.gitlab & teatree.url_classify & teatree.config & teatree.utils.gitlab_project_path
    teatree.forge_client.github_pull_request --> teatree.backends.github & teatree.backends.github.api & teatree.forge_client.gitlab_merge_request & teatree.forge_identity & teatree.types & teatree.utils
    teatree.forge_client.gitlab_mr_state --> teatree.forge_client.trusted_forge & teatree.core & teatree.forge_credentials & teatree.backends.gitlab & teatree.types & teatree.url_classify
    teatree.forge_identity.deployed_role --> teatree.deploy_roles
    teatree.forge_writer.gitlab_write_routing --> teatree.forge_writes.factory_bot_authored & teatree.forge_writer & teatree.forge_identity.deployed_role & teatree.utils
    teatree.incidents.handover_delivery --> teatree.core.models & teatree.config & teatree.core.factory.health_signal
    teatree.session_guard.http_read_proof --> teatree.session_guard.shell_argv & teatree.session_guard.destination_proof
    teatree.incidents.idle_with_pending --> teatree.incidents.stale_exhaustion_window & teatree.seam_default.credentials & teatree.incidents.idle_with_pending_signal & teatree.core.modelkit & teatree.loop.scanners & teatree.core.managers_task_claim & teatree.core.models & teatree.core.managers_admission & teatree.core
    teatree.incidents --> teatree.box_probe.forge_reach_record & teatree.ops.models & teatree.loop.self_improve & teatree.loop & teatree.core.models & teatree.backends.http_retry & teatree.types & teatree.loop.scanners & teatree.core.factory.report
    teatree.ticket_intake.intake_refusal_notice --> teatree.core.colleague_actions & teatree.core.backend_protocols & teatree.forge_writes.factory_bot_authored & teatree.ticket_intake.factory_instance & teatree.ops.models & teatree.seam_default.credentials & teatree.forge_writes.guard & teatree.core & teatree.core.modelkit & teatree.core.models & teatree.utils & teatree.core.mode_resolution & teatree.visibility & teatree.seam_default.repos & teatree.ticket_intake.factory_presence
    teatree.ticket_intake.intake_refine_dispatch --> teatree.seam_default.credentials & teatree.core.models & teatree.loop.slack_answer & teatree.agents.data_fence & teatree.loop.owner_identity & teatree.core & teatree.ticket_intake.start_proposal
    teatree.ticket_intake.intake_requester --> teatree.forge_client.gitlab_issues & teatree.seam_default.credentials & teatree.ticket_intake.factory_presence & teatree.utils & teatree.types & teatree.core
    teatree.ticket_intake.intake_routing --> teatree.seam_default.overlay_settings & teatree.label_match & teatree.core
    teatree.ticket_intake.intake_start_gate --> teatree.ticket_intake.start_proposal & teatree.seam_default.credentials & teatree.ticket_intake.intake_refine_dispatch & teatree.ticket_intake.standing_start & teatree.forge_client.trusted_forge & teatree.utils & teatree.loop & teatree.core & teatree.types & teatree.core.models & teatree.core.modelkit & teatree.loop.dispatch
    teatree.ticket_intake.start_proposal --> teatree.core.models
    teatree.ticket_intake.standing_start --> teatree.label_match & teatree.seam_default.credentials & teatree.ticket_intake.factory_presence & teatree.ticket_intake.intake_requester & teatree.ops.models & teatree.source_activity.actors & teatree.core & teatree.core.models & teatree.types & teatree.deployment_mode
    teatree.approvals.colleague_approval --> teatree.forge_identity & teatree.forge_client.gitlab_merge_request & teatree.types & teatree.core & teatree.core.models & teatree.backends.gitlab & teatree.ops.models & teatree.personal_actions & teatree.forge_client.github_pull_request & teatree.approvals.head_review
    teatree.approvals.attended_merge --> teatree.core & teatree.core.models & teatree.forge_client.github_pull_request & teatree.forge_client.gitlab_merge_request & teatree.hooks & teatree.ops.models
    teatree.approvals.head_review --> teatree.core.models & teatree.forge_client.gitlab_merge_request & teatree.approvals.authorizing_verdict
    teatree.approvals.admin_merge_approval --> teatree.approvals.attended_merge & teatree.backends.gitlab & teatree.approvals.colleague_approval & teatree.forge_client.github_pull_request & teatree.forge_client.gitlab_merge_request & teatree.merge_gates.merge_ask & teatree.operators.operator_handle & teatree.types & teatree.utils & teatree.core & teatree.config & teatree.approvals.devops_owned & teatree.personal_actions & teatree.core.models & teatree.approvals.personal_merge_read
    teatree.approvals.personal_merge_read --> teatree.types & teatree.forge_client.gitlab_merge_request & teatree.forge_client.github_pull_request
    teatree.approvals.admin_approval --> teatree.backends.gitlab & teatree.cli & teatree.approvals.authorizing_verdict & teatree.forge_client.gitlab_merge_request & teatree.ops.models & teatree.approvals.operator_identity & teatree.approvals.operator_merge_scope & teatree.approvals.owner_approval & teatree.core.models & teatree.git_sha & teatree.types & teatree.utils & teatree.core
    teatree.forge_writer.hand_merge_recording --> teatree.forge_writer & teatree.ops.models & teatree.core & teatree.types & teatree.utils
    teatree.merge_gates.merge_ask --> teatree.types & teatree.core.modelkit & teatree.core.models
    teatree.colleague_review.live_review_comments --> teatree.backends.gitlab & teatree.cli
    teatree.ops.management --> teatree.loop.issue_intake_build & teatree.smoke.smoke_short_tier & teatree.owner_asks.option_reading & teatree.loop.inbound_reading & teatree.core.modelkit & teatree.llm & teatree.operators.onboarding_smoke & teatree.operators.first_admin & teatree.smoke.smoke_status & teatree.secret_store.secret_audit & teatree.secret_store.secret_registry & teatree.agent_sandbox & teatree.ticket_database.database_reclaim & teatree.boot.boot_converge & teatree.box_probe.box_names & teatree.box_probe.box_probe & teatree.box_probe.box_probe_rows & teatree.forge_writes.bot_authored_repos & teatree.secret_store.factory_secrets & teatree.forge_identity.forge_auth & teatree.forge_client.forge_read & teatree.box_probe.forge_reach_record & teatree.forge_identity.forge_read_login & teatree.forge_writer & teatree.ops.models & teatree.notion_snapshot & teatree.started_tickets.pr_chain & teatree.outlook.outlook & teatree.user_secrets.personal_mailbox & teatree.started_tickets & teatree.secret_store.secret_manager & teatree.mutant_table & teatree.forge_identity & teatree.operators.operator_link & teatree.seam_default.credentials & teatree.owner_asks & teatree.scorecard & teatree.ticket_intake.intake_start_gate & teatree.ticket_intake.factory_instance & teatree.smoke.smoke_ticket & teatree.smoke.smoke_trigger & teatree.core.management & teatree.dash & teatree.ticket_intake.backlog_handover & teatree.ticket_intake.instance_label_backfill & teatree.operators.operator_handle & teatree.secret_writer.client & teatree.approvals.admin_approval & teatree.core.models.errors & teatree.credential_config & teatree.mcp & teatree.core & teatree.backends & teatree.utils & teatree.core.models & teatree.agents & teatree.secret_store.user_secret_ids & teatree.backends.github & teatree.backends.gitlab & teatree.deploy_roles & teatree.forge_identity.deployed_role & teatree.loop.scanners & teatree.deployment_mode & teatree.hooks._shell_lexer & teatree.merge_gates.e2e_need_assessor & teatree.core.telemetry & teatree.operators.sign_in_link
    teatree.merge_gates.mandatory_e2e_ticket_repos --> teatree.seam_default.repos & teatree.utils & teatree.core & teatree.core.modelkit & teatree.core.models
    teatree.mcp.mcp_tool_errors --> teatree.utils
    teatree.seam_default.mcp_tools --> teatree.ops.models & teatree.notion_snapshot & teatree.outlook.outlook_tools & teatree.owner_asks & teatree.user_secrets.personal_access & teatree.user_secrets.personal_notion & teatree.user_secrets.personal_slack & teatree.secret_store.secret_tools & teatree.core & teatree.backends.types & teatree.types & teatree.mcp & teatree.backends
    teatree.merge_gates.merge_e2e --> teatree.merge_gates.merge_gates & teatree.core & teatree.core.modelkit & teatree.core.models & teatree.types & teatree.forge_client.gitlab_merge_request & teatree.merge_gates.merge_train & teatree.utils
    teatree.merge_gates.merge_gate_note --> teatree.forge_writes.quick_actions & teatree.forge_client.gitlab_merge_request & teatree.merge_gates.merge_gates & teatree.core & teatree.visibility & teatree.loop.scanners & teatree.merge_gates.followup_signal
    teatree.merge_gates.merge_gate_rows --> teatree.merge_critic.critic_retry & teatree.merge_gates.delta_carryover & teatree.forge_client.gitlab_merge_request & teatree.merge_gates.merge_gates & teatree.merge_gates.resurrected_tests & teatree.core & teatree.utils & teatree.types & teatree.core.models
    teatree.merge_gates.merge_guard_live --> teatree.forge_client.gitlab_client & teatree.merge_gates.merge_guard_data & teatree.slack_bot.slack_client & teatree.approvals.colleague_approval & teatree.types
    teatree.merge_gates.merge_rules --> teatree.core & teatree.merge_gates.merge_guard_data & teatree.seam_default.repos & teatree.utils
    teatree.merge_gates.merge_rule_reads --> teatree.core & teatree.core.modelkit & teatree.forge_client.gitlab_merge_request & teatree.merge_gates.merge_e2e & teatree.merge_gates.merge_guard_data & teatree.source_activity.actors & teatree.types & teatree.utils
    teatree.merge_gates.merge_request_review_head --> teatree.utils & teatree.core & teatree.agents & teatree.core.modelkit & teatree.core.models
    teatree.merge_gates.merge_rework --> teatree.brief_fencing.untrusted_text & teatree.core.modelkit & teatree.core.models & teatree.core.models.errors
    teatree.merge_gates.merge_train --> teatree.forge_client.gitlab_merge_request & teatree.core & teatree.types & teatree.utils & teatree.backends.gitlab & teatree.loop.scanners & teatree.merge_gates.followup_signal
    teatree.ops.models --> teatree.core.backend_protocols & teatree.url_classify & teatree.agents & teatree.owner_asks.owner_ask_settings & teatree.owner_asks.owner_ask_pointer & teatree.forge_writes.request & teatree.forge_writes.routes & teatree.utils.gitlab_project_path & teatree.merge_gates.merge_gates & teatree.operators.operator_handle & teatree.seam_default.credentials & teatree.smoke.smoke_score & teatree.secret_store.secret_value & teatree.secret_writer.client & teatree.core.models & teatree.core & teatree.core.modelkit & teatree.types & teatree.utils & teatree.core.notify_targets & teatree.core.forge_url & teatree.secret_store.user_secret_ids & teatree.brief_fencing.untrusted_text & teatree.core.operator_auth.dashboard_roles
    teatree.mutant_table --> teatree.merge_gates.delta_carryover & teatree.forge_writes.bot_authored_repos & teatree.quality & teatree.core & teatree.utils
    teatree.notion_snapshot --> teatree.backends & teatree.types & teatree.utils
    teatree.approvals.colleague_consent --> teatree.core.models & teatree.hooks & teatree.config
    teatree.owner_asks.coordinator_watch --> teatree.ops.models & teatree.owner_asks.owner_ask_settings & teatree.core.admission_pressure & teatree.loop.scanners & teatree.core.models & teatree.core.forge_url & teatree.core.modelkit & teatree.core & teatree.owner_asks & teatree.box_probe.loop_drift & teatree.loops.enable_verdict
    teatree.seam_default.registry --> teatree.seam_default.credentials & teatree.core.models & teatree.config
    teatree.owner_asks --> teatree.agents & teatree.config & teatree.seam_default.credentials & teatree.forge_client.gitlab_mr_state & teatree.ops.models & teatree.started_tickets & teatree.owner_asks.owner_ask_settings & teatree.owner_asks.owner_ask_pointer & teatree.core.models & teatree.utils & teatree.forge_credentials & teatree.loop.scanners & teatree.url_classify & teatree.core & teatree.core.modelkit & teatree.hooks & teatree.paths & teatree.types & teatree.seam_default.repos & teatree.ticket_intake.intake_requester & teatree.forge_client.trusted_forge & teatree.backends.gitlab & teatree.generation & teatree.loop & teatree.core.answering.appliers & teatree.core.factory.health_signal & teatree.core.backend_protocols
    teatree.approvals.owner_merge_scope --> teatree.forge_identity & teatree.forge_writer & teatree.approvals.operator_identity & teatree.core & teatree.utils & teatree.personal_actions
    teatree.approvals.operator_identity --> teatree.core.backend_protocols & teatree.ops.models & teatree.approvals.colleague_consent & teatree.merge_gates.followup_signal & teatree.forge_identity & teatree.forge_writer & teatree.forge_writes.bot_authored_repos & teatree.forge_writes.quick_actions & teatree.forge_client.gitlab_merge_request & teatree.approvals.operator_merge_scope & teatree.approvals.owner_receipts & teatree.approvals.self_maintained & teatree.approvals.owner_merge & teatree.merge_critic.second_opinion & teatree.approvals.owner_approval & teatree.cli & teatree.core & teatree.core.models & teatree.backends.gitlab & teatree.hooks & teatree.loop.scanners & teatree.utils & teatree.approvals.person_act
    teatree.merge_gates.stray_nits --> teatree.core & teatree.loop.scanners & teatree.merge_gates.followup_signal & teatree.forge_client.gitlab_merge_request & teatree.visibility & teatree.core.backend_protocols & teatree.types
    teatree.merge_gates.renovate_fix --> teatree.core.backend_protocols & teatree.approvals.authorizing_verdict & teatree.merge_gates.merge_e2e & teatree.backends.gitlab & teatree.seam_default.repos & teatree.seam_default.credentials & teatree.merge_gates.followup_signal & teatree.forge_client.gitlab_merge_request & teatree.merge_gates.merge_rework & teatree.source_activity.actors & teatree.core & teatree.loop.scanners & teatree.utils & teatree.types & teatree.core.models & teatree.core.modelkit & teatree.loop & teatree.auto_tickets
    teatree.approvals.owner_receipts --> teatree.approvals.admin_merge_approval & teatree.agent_sandbox & teatree.forge_writer & teatree.forge_client.github_pull_request & teatree.forge_client.gitlab_merge_request & teatree.utils & teatree.utils.gitlab_project_path & teatree.approvals.person_orders & teatree.source_activity.actors & teatree.approvals.colleague_approval & teatree.core.models & teatree.merge_gates.merge_e2e & teatree.core & teatree.types & teatree.approvals.review_receipts
    teatree.approvals.review_receipts --> teatree.forge_writer & teatree.core.models & teatree.utils
    teatree.approvals.person_orders --> teatree.forge_writer & teatree.core.models & teatree.core
    teatree.approvals.github_operator_approval --> teatree.approvals.person_act & teatree.cli & teatree.core & teatree.core.models & teatree.core.operator_auth.dashboard_roles & teatree.deploy_roles & teatree.forge_writer & teatree.task_queues & teatree.utils
    teatree.approvals.person_act --> teatree.forge_writer & teatree.approvals.owner_receipts & teatree.approvals.person_orders & teatree.core.models & teatree.utils
    teatree.merge_gates.keystone_merge --> teatree.merge_gates.followup_signal & teatree.loop.scanners & teatree.core & teatree.loop & teatree.core.models
    teatree.merge_gates.followup_signal --> teatree.loop.scanners
    teatree.operators.sign_in_link --> teatree.ops.models & teatree.operators.operator_link & teatree.core
    teatree.operators.operator_link --> teatree.ops.models & teatree.operators.operator_handle & teatree.core.models & teatree.seam_default.credentials & teatree.core
    teatree.owner_asks.option_reading --> teatree.agents & teatree.llm & teatree.core.models & teatree.core.modelkit & teatree.loop.inbound_reading & teatree.core.factory.report
    teatree.seam_default --> teatree.smoke.smoke_short_tier & teatree.smoke.smoke_trigger & teatree.user_secrets & teatree.utils.git_forge & teatree.merge_gates.merge_e2e & teatree.approvals.colleague_approval & teatree.forge_client.gitlab_merge_request & teatree.seam_default.playwright_pin & teatree.forge_client.decision_snippets & teatree.seam_default.registry_keys & teatree.user_secrets.slack_user_token & teatree.smoke.smoke_status & teatree.smoke.smoke_followup & teatree.merge_gates.merge_ask & teatree.merge_gates.ci_testing_evidence & teatree.merge_gates.e2e_need_assessor & teatree.merge_gates.e2e_need_paths & teatree.cleanup_proof & teatree.seam_default.repos & teatree.box_probe.connector_preflight & teatree.seam_default.credentials & teatree.forge_writes.factory_bot_authored & teatree.forge_writes.bot_authored_repos & teatree.ticket_intake.factory_instance & teatree.seam_default.followup_jobs & teatree.approvals.owner_reviewer & teatree.incidents.handover_delivery & teatree.colleague_review.live_review_comments & teatree.seam_default.mcp_tools & teatree.merge_gates.merge_guard_data & teatree.merge_gates.merge_guard_live & teatree.merge_gates.merge_rules & teatree.merge_gates.merge_rule_reads & teatree.ticket_intake.work_item_routing & teatree.colleague_review.broadcast_links & teatree.started_tickets & teatree.owner_asks & teatree.approvals.self_maintained & teatree.agent_sandbox & teatree.merge_gates.mandatory_e2e_ticket_repos & teatree.ticket_intake.intake_routing & teatree.owner_asks.planning_questions & teatree.approvals.owner_merge_scope & teatree.box_probe.box_pressure_evidence & teatree.colleague_review.broadcast_ownership & teatree.brief_fencing.cold_review_result & teatree.merge_critic.critic_contract & teatree.merge_critic.critic_lineage & teatree.merge_critic.critic_rounds & teatree.merge_critic.critic_refusals & teatree.started_tickets.factory_branch & teatree.started_tickets.title_shape & teatree.ticket_intake.factory_presence & teatree.brief_fencing.fenced_briefs & teatree.colleague_review.first_review_request & teatree.forge_client.forge_branch_index & teatree.forge_client.forge_merged_lookup & teatree.forge_client.pool & teatree.forge_writes & teatree.forge_writes.quick_actions & teatree.forge_client.gitlab_mr_state & teatree.incidents.idle_with_pending & teatree.incidents & teatree.ticket_intake.intake_start_gate & teatree.merge_gates.merge_request_review_head & teatree.ops.models & teatree.mutant_table & teatree.owner_asks.option_reading & teatree.owner_asks.owner_expedite & teatree.brief_fencing.parent_result_brief & teatree.owner_asks.question_answers & teatree.incidents.requeue_preflight & teatree.colleague_review.review_ping & teatree.secret_store.rotated_token & teatree.incidents.route_fallback & teatree.merge_critic.second_opinion & teatree.approvals.self_review_author & teatree.session_guard.session_guard & teatree.merge_gates.ship_ci_reads & teatree.slack_bot.slack_listener & teatree.source_activity & teatree.started_tickets.ticket_identity & teatree.brief_fencing.untrusted_text & teatree.box_probe.telemetry_ledger & teatree.forge_identity & teatree.forge_writes.guard & teatree.forge_writes.glab & teatree.forge_writes.receipts & teatree.approvals.owner_approval & teatree.smoke.smoke_rubric & teatree.session_guard.deny_list & teatree.approvals.admin_merge_approval & teatree.ticket_intake.standing_start & teatree.google_tokens & teatree.forge_writer.hand_merge_recording & teatree.source_activity.job_reactions & teatree.core & teatree.types & teatree.loop & teatree.utils & teatree.core.models & teatree.loops & teatree.colleague_review.review_nag_mention & teatree.merge_gates.renovate_fix & teatree.secret_store.secret_manager & teatree.paths & teatree.user_secrets.personal_notion & teatree.deploy_roles & teatree.user_secrets.personal_access & teatree.deployment_mode & teatree.colleague_review.review_handover & teatree.config & teatree.approvals.devops_owned & teatree.core.answering.appliers & teatree.scan_signal & teatree.backends.pubsub & teatree.backends.gitlab & teatree.core.notify_targets & teatree.on_behalf_gate & teatree.loop.self_improve & teatree.core.managers_admission & teatree.loop.inbound_reading & teatree.core.managers_task_claim & teatree.agents & teatree.loop.scanners & teatree.core.factory.health_signal & teatree.core.backend_protocols & teatree.cli & teatree.forge_client.github_pull_request & teatree.seam_default.e2e_repo
    teatree.seam_default.registry_keys --> teatree.core
    teatree.seam_default.overlay_settings --> teatree.secret_store.secret_registry & teatree.forge_identity.entries & teatree.utils & teatree.visibility
    teatree.merge_gates.own_mr_scope --> teatree.seam_default.repos & teatree.forge_writes.bot_authored_repos
    teatree.merge_gates.own_mr_head --> teatree.core & teatree.core.models & teatree.forge_client.gitlab_merge_request & teatree.loop.scanners & teatree.merge_gates.merge_gate_rows & teatree.merge_gates.followup_signal & teatree.merge_gates.merge_e2e & teatree.merge_gates.merge_train & teatree.merge_gates.own_mr_scope & teatree.types & teatree.utils
    teatree.merge_gates.own_mr_merge --> teatree.core.colleague_actions & teatree.core.backend_protocols & teatree.approvals.colleague_approval & teatree.approvals.authorizing_verdict & teatree.merge_critic.critic_contract & teatree.merge_critic.critic_retry & teatree.merge_critic.critic_rounds & teatree.merge_gates.delta_carryover & teatree.merge_gates.factory_mr_facts & teatree.merge_gates.followup_signal & teatree.forge_client.gitlab_merge_request & teatree.merge_gates.keystone_merge & teatree.merge_gates.merge_gate_note & teatree.merge_gates.merge_gate_rows & teatree.merge_gates.merge_gates & teatree.merge_gates.merge_rework & teatree.merge_gates.merge_train & teatree.merge_gates.stray_nits & teatree.approvals.operator_identity & teatree.approvals.operator_merge_scope & teatree.merge_gates.own_mr_scope & teatree.merge_gates.renovate_fix & teatree.merge_gates.resurrected_tests & teatree.merge_critic.critic_refusals & teatree.forge_identity & teatree.utils & teatree.core & teatree.types & teatree.agents & teatree.loop.scanners & teatree.core.models & teatree.merge_gates.merge_e2e & teatree.personal_actions & teatree.merge_gates.scan_budget & teatree.merge_gates.own_mr_head & teatree.approvals.head_review
    teatree.approvals.owner_approval --> teatree.core & teatree.forge_writes.bot_authored_repos & teatree.forge_client.gitlab_merge_request & teatree.source_activity.actors & teatree.utils
    teatree.owner_asks.owner_expedite --> teatree.core.backend_protocols & teatree.core.models & teatree.loop.inbound_classifier & teatree.utils
    teatree.approvals.owner_merge --> teatree.types
    teatree.box_probe.on_behalf_probe --> teatree.box_probe.box_probe_rows & teatree.core & teatree.core.models & teatree.core.modelkit
    teatree.box_probe.owner_message_filing_probe --> teatree.box_probe.box_probe_rows & teatree.ops.models & teatree.owner_asks.owner_ask_settings & teatree.owner_asks
    teatree.approvals.approval_outcome --> teatree.core & teatree.loop.scanners
    teatree.approvals.own_login_approval --> teatree.approvals.colleague_consent & teatree.approvals.owner_approval & teatree.backends.gitlab & teatree.forge_client.gitlab_merge_request & teatree.forge_writes.bot_authored_repos & teatree.utils
    teatree.approvals.owner_reviewer --> teatree.core.colleague_actions & teatree.core.backend_protocols & teatree.approvals.approval_outcome & teatree.approvals.own_login_approval & teatree.forge_writer & teatree.backends.gitlab & teatree.approvals.colleague_consent & teatree.seam_default.credentials & teatree.forge_writes.bot_authored_repos & teatree.forge_client.gitlab_merge_request & teatree.approvals.operator_identity & teatree.approvals.operator_merge_scope & teatree.approvals.owner_approval & teatree.cli & teatree.types & teatree.core.mode_resolution & teatree.core & teatree.config & teatree.utils & teatree.core.models & teatree.loop & teatree.loops.enable_verdict & teatree.loop.scanners & teatree.personal_actions
    teatree.incidents.owner_stop_refusal --> teatree.agents
    teatree.brief_fencing.parent_result_brief --> teatree.brief_fencing.cold_review_result & teatree.brief_fencing.untrusted_text & teatree.core.models
    teatree.secret_store.pass_store --> teatree.secret_store.secret_registry & teatree.utils
    teatree.utils.peer_checked_socket --> teatree.utils
    teatree.started_tickets.pr_chain --> teatree.core.models
    teatree.owner_asks.question_answers --> teatree.types & teatree.core.notify_targets
    teatree.incidents.requeue_preflight --> teatree.incidents.route_fallback & teatree.core.models
    teatree.merge_gates.resurrected_tests --> teatree.merge_gates.delta_carryover & teatree.merge_gates.merge_gates & teatree.utils
    teatree.colleague_review.review_nag_mention --> teatree.seam_default.repos & teatree.seam_default.credentials & teatree.seam_default.overlay_settings & teatree.core
    teatree.colleague_review.review_ping --> teatree.core.backend_protocols & teatree.seam_default.credentials & teatree.colleague_review.review_nag_mention & teatree.backends.slack & teatree.types & teatree.core.models & teatree.core.notify_targets
    teatree.colleague_review.review_rerequest --> teatree.core.colleague_actions & teatree.core.backend_protocols & teatree.forge_client.gitlab_merge_request & teatree.colleague_review.review_nag_mention & teatree.colleague_review.review_ping & teatree.source_activity.actors & teatree.core.models & teatree.on_behalf_gate & teatree.loop.scanners & teatree.types & teatree.core
    teatree.secret_store.rotated_token --> teatree.backends.slack & teatree.types & teatree.utils & teatree.secret_store.secret_manager
    teatree.incidents.route_fallback --> teatree.incidents.owner_stop_refusal & teatree.config & teatree.agents & teatree.core.modelkit & teatree.loop & teatree.core.models
    teatree.merge_critic.second_opinion --> teatree.mcp & teatree.credential_dispatch & teatree.brief_fencing.untrusted_text & teatree.ops.models & teatree.llm & teatree.core & teatree.core.modelkit & teatree.utils & teatree.agents & teatree.core.models
    teatree.secret_store.secret_audit --> teatree.utils & teatree.secret_store.secret_registry & teatree.secret_store.user_secret_ids
    teatree.secret_store.secret_manager --> teatree.utils & teatree.secret_store.factory_secrets & teatree.secret_store.secret_registry & teatree.secret_store.set_up_secret & teatree.core & teatree.user_secrets.personal_access & teatree.user_secrets & teatree.secret_store.user_secret_ids & teatree.ops.models
    teatree.secret_store.set_up_secret --> teatree.secret_store.factory_secrets & teatree.secret_store.secret_registry & teatree.secret_writer.client
    teatree.secret_store.secret_registry --> teatree.config & teatree.forge_identity.entries & teatree.secret_store.secret_label & teatree.utils & teatree.secret_store.user_secret_ids & teatree.deploy_roles
    teatree.secret_store.secret_label --> teatree.secret_store.user_secret_ids & teatree.deploy_roles
    teatree.secret_store.secret_mounts --> teatree.secret_store.secret_registry & teatree.secret_store.user_secret_ids & teatree.deploy_roles
    teatree.secret_writer --> teatree.utils.peer_checked_socket & teatree.secret_store.secret_registry & teatree.google_tokens & teatree.secret_writer.client & teatree.secret_store.secret_value & teatree.secret_store.factory_secrets & teatree.types & teatree.secret_store.user_secret_ids & teatree.agent_sandbox.kube_api & teatree.secret_store.secret_mounts
    teatree.secret_writer.client --> teatree.utils.peer_checked_socket & teatree.deploy_layout
    teatree.approvals.self_maintained --> teatree.utils.gitlab_project_path & teatree.seam_default.registry & teatree.core.colleague_actions & teatree.core.mode_resolution & teatree.on_behalf_gate & teatree.core.models & teatree.config
    teatree.approvals.self_review_author --> teatree.core.backend_protocols & teatree.seam_default.credentials & teatree.config
    teatree.session_guard.session_actions --> teatree.session_guard.http_read_proof & teatree.session_guard.command_inventory & teatree.session_guard.git_commands & teatree.session_guard.shell_argv & teatree.session_guard.destination_proof & teatree.session_guard.embedded_programs & teatree.utils
    teatree.session_guard.session_guard --> teatree.session_guard.session_actions & teatree.session_guard.canary & teatree.session_guard.deny_list & teatree.agents & teatree.core.models & teatree.utils & teatree.core & teatree.core.modelkit
    teatree.outlook.outlook --> teatree.seam_default.credentials & teatree.utils
    teatree.outlook.outlook_tools --> teatree.outlook.outlook & teatree.user_secrets.personal_mailbox & teatree.core & teatree.mcp
    teatree.secret_store.secret_tools --> teatree.secret_store.factory_secrets & teatree.ops.models & teatree.user_secrets.personal_access & teatree.secret_store.secret_manager & teatree.secret_writer.client & teatree.core & teatree.mcp & teatree.secret_store.user_secret_ids
    teatree.session_guard.shell_argv --> teatree.session_guard.shell_segments & teatree.session_guard.embedded_programs & teatree.session_guard.cli_launcher & teatree.agents
    teatree.session_guard.shell_segments --> teatree.agents & teatree.hooks._shell_lexer
    teatree.started_tickets.shipping_hold --> teatree.core.models
    teatree.operators.first_admin --> teatree.operators.operator_handle & teatree.ops.models
    teatree.slack_bot.slack_client --> teatree.slack_bot._http & teatree.secret_store.secret_registry & teatree.user_secrets.slack_user_token & teatree.backends.slack
    teatree.user_secrets.slack_user_token --> teatree.seam_default.credentials & teatree.ops.models & teatree.operators.operator_handle & teatree.secret_store.pass_store & teatree.secret_store.secret_registry & teatree.llm
    teatree.operators.onboarding_smoke --> teatree.seam_default.credentials & teatree.ops.models & teatree.user_secrets.personal_access & teatree.core.answering.card_authority & teatree.core & teatree.core.notify_targets & teatree.loop.question_binding & teatree.core.models
    teatree.user_secrets.personal_access --> teatree.ops.models & teatree.operators.operator_handle & teatree.secret_store.pass_store & teatree.secret_store.secret_registry & teatree.core.models & teatree.core & teatree.deployment_mode
    teatree.user_secrets.personal_mailbox --> teatree.ops.models & teatree.operators.operator_handle & teatree.outlook.outlook & teatree.user_secrets.personal_access & teatree.secret_store.secret_registry & teatree.secret_writer.client
    teatree.user_secrets.personal_notion --> teatree.user_secrets.personal_access & teatree.secret_store.secret_registry & teatree.backends & teatree.ops.models
    teatree.user_secrets.personal_slack --> teatree.seam_default.credentials & teatree.ops.models & teatree.user_secrets.personal_access & teatree.user_secrets.slack_user_token & teatree.backends.slack & teatree.core & teatree.core.models & teatree.types
    teatree.slack_bot.slack_listener --> teatree.secret_store.rotated_token & teatree.types & teatree.backends.slack
    teatree.smoke.smoke_blockers --> teatree.seam_default.credentials & teatree.core & teatree.config
    teatree.smoke.smoke_fix_ticket --> teatree.ops.models & teatree.core.backend_protocols & teatree.core & teatree.seam_default.repos & teatree.smoke.smoke_blockers & teatree.smoke.smoke_rubric & teatree.smoke.smoke_ticket & teatree.ticket_intake.factory_instance
    teatree.smoke.smoke_short_tier --> teatree.core.backend_protocols & teatree.smoke.smoke_fix_ticket & teatree.smoke.smoke_ticket & teatree.core & teatree.core.answering.appliers & teatree.core.modelkit & teatree.core.models & teatree.seam_default.credentials & teatree.smoke.smoke_rubric
    teatree.smoke.smoke_stuck_ticket --> teatree.seam_default.credentials & teatree.seam_default.repos & teatree.smoke.smoke_blockers & teatree.smoke.smoke_ticket & teatree.core & teatree.utils
    teatree.smoke.smoke_followup --> teatree.smoke.smoke_fix_ticket & teatree.core.backend_protocols & teatree.smoke.smoke_trigger & teatree.seam_default.repos & teatree.smoke.connector_probes & teatree.ops.models & teatree.smoke.smoke_blockers & teatree.smoke.smoke_rubric & teatree.smoke.smoke_ticket & teatree.smoke.smoke_scorecard & teatree.smoke.worker_probes & teatree.loop.scanners & teatree.config & teatree.utils & teatree.core.models & teatree.core & teatree.types & teatree.core.modelkit & teatree.smoke.smoke_stuck_ticket
    teatree.smoke.smoke_status --> teatree.core.backend_protocols & teatree.seam_default.credentials & teatree.smoke.smoke_ticket & teatree.core & teatree.seam_default.repos
    teatree.smoke.smoke_trigger --> teatree.smoke.smoke_short_tier & teatree.core.backend_protocols & teatree.loops & teatree.seam_default.credentials & teatree.seam_default.repos & teatree.ticket_intake.factory_instance & teatree.ticket_intake.intake_start_gate & teatree.ops.models & teatree.smoke.smoke_ticket & teatree.smoke.worker_probes & teatree.loop.scanners & teatree.core & teatree.core.models & teatree.utils & teatree.types
    teatree.smoke.effect_window --> teatree.core.models
    teatree.smoke.effect_probes --> teatree.smoke.effect_window & teatree.smoke.smoke_rubric & teatree.core.answering.appliers & teatree.core.modelkit & teatree.core.models & teatree.generation & teatree.loops & teatree.loops.enable_verdict & teatree.paths & teatree.types & teatree.utils
    teatree.smoke.smoke_effect_checks --> teatree.core.modelkit & teatree.core.models & teatree.smoke.effect_probes & teatree.smoke.effect_window & teatree.smoke.smoke_check & teatree.smoke.smoke_rubric & teatree.smoke.worker_probes
    teatree.smoke.smoke_ticket --> teatree.core.backend_protocols & teatree.smoke.smoke_effect_checks & teatree.smoke.connector_probes & teatree.seam_default.credentials & teatree.ticket_intake.factory_instance & teatree.forge_writes & teatree.seam_default.registry & teatree.seam_default.overlay_settings & teatree.smoke.slack_user_read & teatree.smoke.smoke_rubric & teatree.smoke.smoke_check & teatree.smoke.smoke_mailbox_checks & teatree.smoke.smoke_scenario_checks & teatree.smoke.smoke_worker_checks & teatree.smoke.smoke_run_pod_checks & teatree.utils & teatree.types & teatree.core & teatree.agents & teatree.core.notify_targets & teatree.seam_default.repos & teatree.visibility
    teatree.smoke.coordinator_probes --> teatree.core.backend_protocols & teatree.smoke.worker_probes & teatree.core.models & teatree.core & teatree.loop.slack_answer & teatree.core.modelkit & teatree.smoke.smoke_rubric
    teatree.smoke.live_probes --> teatree.seam_default.registry & teatree.smoke.smoke_rubric & teatree.smoke.smoke_worker_checks & teatree.smoke.worker_probes & teatree.core.management
    teatree.smoke.smoke_run_pod_checks --> teatree.smoke.smoke_check & teatree.agents
    teatree.smoke.colleague_review_probe --> teatree.seam_default.credentials & teatree.smoke.review_channel_pass & teatree.smoke.smoke_rubric & teatree.smoke.worker_probes & teatree.core.models & teatree.loops & teatree.core.mode_resolution & teatree.core & teatree.loops.enable_verdict & teatree.loop & teatree.core.colleague_actions & teatree.core.factory.phase_task_mint & teatree.loop.scanners & teatree.core.modelkit & teatree.types
    teatree.smoke.review_channel_pass --> teatree.core.backend_protocols & teatree.ops.models & teatree.backends & teatree.core & teatree.core.models & teatree.loop.scanners & teatree.loop.dispatch_tables & teatree.url_classify & teatree.loop.dispatch & teatree.loop & teatree.types
    teatree.smoke.mcp_access_probe --> teatree.config & teatree.smoke.worker_probes & teatree.mcp & teatree.smoke.smoke_rubric & teatree.deployment_mode & teatree.user_secrets.personal_access & teatree.utils
    teatree.smoke.previous_run_probe --> teatree.ticket_database.database_reclaim & teatree.smoke.smoke_rubric & teatree.smoke.worker_probes & teatree.core.models
    teatree.ticket_database.shared_db_login --> teatree.seam_default.credentials & teatree.utils
    teatree.smoke.smoke_mailbox_checks --> teatree.smoke.smoke_check
    teatree.smoke.smoke_score --> teatree.seam_default.overlay_settings & teatree.core
    teatree.smoke.smoke_scorecard --> teatree.core.backend_protocols & teatree.ops.models & teatree.scorecard & teatree.smoke.smoke_rubric & teatree.smoke.smoke_score & teatree.smoke.worker_probes & teatree.loop.scanners & teatree.core.models & teatree.core
    teatree.smoke.smoke_scenario_checks --> teatree.smoke.smoke_check
    teatree.smoke.smoke_scenario_probes --> teatree.box_probe.box_probe_rows & teatree.box_probe.critical_workflows & teatree.forge_writer & teatree.smoke.worker_probes & teatree.core.models & teatree.core.modelkit & teatree.smoke.smoke_rubric
    teatree.smoke.smoke_worker_checks --> teatree.smoke.smoke_check
    teatree.smoke.worker_host_probes --> teatree.agent_sandbox & teatree.box_probe.box_probe_model & teatree.box_probe.box_probe_rows & teatree.ops.models & teatree.smoke.smoke_rubric & teatree.smoke.smoke_worker_checks & teatree.smoke.worker_probes & teatree.core.models & teatree.config & teatree.loops
    teatree.smoke.worker_probes --> teatree.smoke.slack_user_read & teatree.smoke.smoke_blockers & teatree.smoke.smoke_rubric & teatree.loop.scanners & teatree.core.models & teatree.loop & teatree.core & teatree.utils
    teatree.source_activity --> teatree.ticket_intake.factory_instance & teatree.forge_client.gitlab_merge_request & teatree.ops.models & teatree.source_activity.actors & teatree.brief_fencing.untrusted_text & teatree.utils & teatree.core & teatree.types & teatree.core.models & teatree.loop.scanners
    teatree.source_activity.actors --> teatree.backends.gitlab & teatree.core
    teatree.incidents.stale_exhaustion_window --> teatree.token_report & teatree.credential_config & teatree.token_rows
    teatree.scorecard --> teatree.utils & teatree.forge_client.github_pull_request & teatree.forge_client.gitlab_merge_request & teatree.core & teatree.loop.scanners & teatree.core.modelkit & teatree.core.models
    teatree.started_tickets --> teatree.agent_sandbox & teatree.forge_identity & teatree.utils.gitlab_project_path & teatree.ticket_intake.factory_instance & teatree.ops.models & teatree.started_tickets.shipping_hold & teatree.brief_fencing.untrusted_text & teatree.seam_default.credentials & teatree.ticket_intake.intake_start_gate & teatree.ticket_intake.intake_refusal_notice & teatree.cleanup_proof.live_remote & teatree.forge_writer.rules & teatree.forge_client.forge_merged_lookup & teatree.forge_client.carried_branch_read & teatree.started_tickets.factory_branch & teatree.core.management & teatree.core.modelkit & teatree.core.factory.phase_task_mint & teatree.core.models.errors & teatree.loop.owner_card_composer & teatree.loop.preset_resolution & teatree.core.managers_task_claim & teatree.types & teatree.core.models & teatree.loop.slack_answer & teatree.core.owner_question_message & teatree.paths & teatree.core.forge_url & teatree.backends & teatree.core & teatree.loop & teatree.core.repair_loop & teatree.loop.scanners & teatree.config & teatree.utils & teatree.core.mode_resolution & teatree.agents & teatree.hooks & teatree.visibility & teatree.deploy_roles & teatree.core.factory.health_signal & teatree.core.backend_protocols & teatree.utils.git_forge & teatree.request_cache
    teatree.session_guard.deny_list --> teatree.hooks._shell_lexer & teatree.seam_default.repos & teatree.forge_writer.rules & teatree.session_guard.git_commands & teatree.session_guard.session_actions & teatree.session_guard.command_inventory & teatree.session_guard.shell_argv & teatree.session_guard.shell_changes & teatree.hooks & teatree.utils & teatree.agents
    teatree.session_guard.shell_changes --> teatree.session_guard.file_changes & teatree.session_guard.cli_launcher & teatree.hooks & teatree.utils & teatree.agents
    teatree.session_guard.file_changes --> teatree.utils & teatree.agents
    teatree.box_probe.telemetry_ledger --> teatree.utils & teatree.path_helpers & teatree.config
    teatree.started_tickets.ticket_identity --> teatree.core.models & teatree.core.forge_url & teatree.core
    teatree.forge_client.trusted_forge --> teatree.seam_default.credentials & teatree.core & teatree.utils
    teatree.brief_fencing.untrusted_text --> teatree.core.models
    teatree.merge_gates.work_in_flight --> teatree.core.modelkit & teatree.core.models
    teatree.ticket_intake.work_item_routing --> teatree.seam_default.repos & teatree.seam_default.credentials & teatree.core
    teatree.box_probe.write_window_guard --> teatree.utils
    teatree.user_secrets --> teatree.core.admission & teatree.core.modelkit & teatree.credential_health & teatree.scan_signal & teatree.task_queues & teatree.types & teatree.forge_identity.introspection & teatree.ops.models & teatree.outlook.outlook & teatree.user_secrets.personal_slack & teatree.secret_store.secret_registry & teatree.secret_writer.client & teatree.seam_default.overlay_settings & teatree.forge_identity.introspect & teatree.dash & teatree.backends & teatree.core & teatree.backends.slack & teatree.utils & teatree.llm & teatree.secret_store.factory_secrets & teatree.secret_store.user_secret_ids & teatree.core.models
    teatree.google_tokens --> teatree.backends.pubsub
    teatree.owner_asks.owner_ask_pointer --> teatree.hooks
    teatree.owner_asks.owner_ask_settings --> teatree.seam_default.registry
    teatree.forge_client.decision_snippets --> teatree.forge_client.forge_read & teatree.forge_identity & teatree.core.models
    teatree.forge_client.forge_read --> teatree.config & teatree.forge_client.forge_download & teatree.seam_default.overlay_settings & teatree.forge_identity & teatree.forge_identity.introspect & teatree.forge_client.pool & teatree.utils.gitlab_project_path & teatree.ops.models & teatree.utils
    teatree.ticket_database.reclaim_disposition --> teatree.core.models
    teatree.ticket_database.database_reclaim --> teatree.ticket_database.reclaim_disposition & teatree.ticket_database & teatree.ticket_database.shared_db_login & teatree.utils & teatree.core.models
    teatree.ticket_database --> teatree.utils & teatree.hooks._shell_lexer
    teatree.owner_asks.planning_questions --> teatree.ops.models & teatree.owner_asks.question_answers & teatree.source_activity.actors & teatree.core.models.errors & teatree.core & teatree.core.modelkit & teatree.loop.scanners & teatree.core.models & teatree.core.notify_targets
    teatree.colleague_review.review_handover --> teatree.forge_client.trusted_forge & teatree.seam_default.repos & teatree.types & teatree.utils
    teatree.pickup_window --> teatree.deployment_mode
    teatree.approvals.devops_owned --> teatree.backends.gitlab & teatree.core & teatree.config & teatree.types
    teatree.merge_gates.scan_budget --> teatree.loop.scanners & teatree.merge_gates.followup_signal
    teatree.core.cost --> teatree.config & teatree.core.modelkit & teatree.pricing
    teatree.deploy_layout
    teatree.admin_gunicorn
    teatree.setting_prefix
    teatree.dream_constants
    teatree.mount_identity
    teatree.request_cache
    teatree.label_match
    teatree.types
    teatree.scan_signal
    teatree.harness_skills
    teatree.pricing
    teatree.verification
    teatree.templates
    teatree.claude_sessions
    teatree.hooks._shell_ansi_c
    teatree.hooks._shell_input
    teatree.task_queues
    teatree.timeouts
    teatree.core.evidence.forge_content
    teatree.core.admission_pressure
    teatree.core.factory.health_signal
    teatree.core.factory.event_scrub
    teatree.core.operator_auth.dashboard_roles
    teatree.core.worktree.venue
    teatree.core.review.severity_words
    teatree.core.models.errors
    teatree.core.repair_loop
    teatree.core.managers_overlay
    teatree.core.intake.github_events
    teatree.core.schema_readiness
    teatree.backends.errors
    teatree.backends.http_retry
    teatree.backends.types
    teatree.cli._format_opts
    teatree.loop.statusline_palette
    teatree.loop.loop_cadences
    teatree.db
    teatree.failure_signatures
    teatree.core.colleague_actions
    teatree.backends.review_requests
    teatree.agents.claude_lane
    teatree.loop.statusline_grants
    teatree.loops.dream.pass_config
    teatree.loops.dream.transcript_files
    teatree.loop.inbound_classifier
    teatree.loop.url_specificity
    teatree.instance_id
    teatree.generation
    teatree.git_sha
    teatree.on_behalf_gate
    teatree.slack_mrkdwn
    teatree.memory_audit
    teatree.slack_bot._http
    teatree.llm.agent_models
    teatree.boot.init_step_limits
    teatree.boot.fleet_split
    teatree.box_probe.box_probe_rows
    teatree.merge_gates.ci_head_pipeline
    teatree.session_guard.cli_launcher
    teatree.session_guard.command_inventory
    teatree.utils.exception_chain
    teatree.forge_client.forge_download
    teatree.forge_identity.entries
    teatree.box_probe.forge_reach_record
    teatree.forge_writes.log_text
    teatree.forge_writes.quick_actions
    teatree.session_guard.git_commands
    teatree.utils.gitlab_project_path
    teatree.incidents.idle_with_pending_signal
    teatree.merge_gates.merge_gates
    teatree.merge_gates.merge_guard_data
    teatree.operators.operator_handle
    teatree.approvals.operator_merge_scope
    teatree.approvals
    teatree.boot
    teatree.box_probe
    teatree.brief_fencing
    teatree.colleague_review
    teatree.forge_client
    teatree.merge_critic
    teatree.merge_gates
    teatree.operators
    teatree.ops
    teatree.outlook
    teatree.secret_store
    teatree.session_guard
    teatree.slack_bot
    teatree.smoke
    teatree.ticket_intake
    teatree.operators.password_free_backend
    teatree.secret_store.secret_value
    teatree.merge_gates.ship_ci_reads
    teatree.operators.sign_in_backend
    teatree.smoke.smoke_rubric
    teatree.smoke.smoke_check
    teatree.secret_store.user_secret_ids
    teatree.core.provision.provision_report
```
