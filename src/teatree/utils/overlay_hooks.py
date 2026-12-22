from typing import Any


class OptionalHooks:
    """Hooks an overlay may answer: core calls the ones that are set and skips the rest.

    ``None`` is the shipped default, so a call site reads ``overlay.<hook>`` and never probes for it.
    """

    # provisioning
    cleanup_proof: Any = None
    declared_binaries: Any = None
    secret_store: Any = None

    # runtime
    admission_capacity: Any = None
    always_followed_gitlab_projects: Any = None
    agent_env: Any = None
    agent_sandbox: Any = None
    answer_appliers: Any = None
    arm_session_guard: Any = None
    dispatch_scanners: Any = None
    doctor_checks: Any = None
    incidents: Any = None
    instance_name: Any = None
    intake_notice_scanners: Any = None
    keep_interrupted_work: Any = None
    leaks_into_live_spans: Any = None
    loop_ticket_overlay: Any = None
    memory_evidence: Any = None
    process_table_peers: Any = None
    replayed_jobs: Any = None
    requeue: Any = None
    route_fallback: Any = None
    scheduled_smoke: Any = None
    self_improve_detectors: Any = None
    session_guard: Any = None
    smoke_start_refusal: Any = None
    stuck_ticket_sweep: Any = None
    token_brakes_apply: Any = None
    unpublished_work: Any = None

    # review
    admits_incoming_event: Any = None
    approved_at_head: Any = None
    armed_merge: Any = None
    broadcast_links: Any = None
    changes_runtime_frontend: Any = None
    clear_held_by_critic: Any = None
    coding_self_check: Any = None
    first_review_requests: Any = None
    hand_merge_record: Any = None
    hold_or_arm_review: Any = None
    instance_labels: Any = None
    intake_assignee_scope: Any = None
    intake_free_seats: Any = None
    intake_holds: Any = None
    intake_refusal: Any = None
    intake_unclaimed_holders: Any = None
    is_admin_login: Any = None
    live_comments: Any = None
    loop_merge_guard: Any = None
    merge_approval: Any = None
    merge_lineage: Any = None
    merge_scope: Any = None
    mr_ci: Any = None
    not_ours_to_fix: Any = None
    open_thread_activity: Any = None
    owned_urls: Any = None
    owner_voice_forbidden_on: Any = None
    owns_forge_item: Any = None
    posts_first_review_requests: Any = None
    prior_rounds_block: Any = None
    reacting_for_ticket: Any = None
    red_mr_fix_note: Any = None
    review_group_mention: Any = None
    review_handover_link: Any = None
    review_nag_text: Any = None
    second_opinion: Any = None
    set_aside_leftovers: Any = None
    self_review_author: Any = None
    skipped_start_proposals: Any = None
    start_linked_issue: Any = None
    start_on_standing_yes: Any = None
    start_or_requeue_skipped: Any = None
    target_merge_reason: Any = None
    ticket_repo_exempt_from_mandatory_e2e: Any = None
    train_car: Any = None
    unparked_holders: Any = None
    verification_self_check: Any = None
    waived_critic_items: Any = None
    warn_before_push: Any = None

    # connectors
    branch_index: Any = None
    connect_listener: Any = None
    forge_pool_client: Any = None
    forge_writes: Any = None
    mcp_caller_role: Any = None
    mcp_stdio_person: Any = None
    merged_branch_field: Any = None
    notion_own_token: Any = None
    owner_expedite: Any = None
    owner_identity: Any = None
    push_lane: Any = None
    remote_token: Any = None
    token_auth: Any = None

    # metadata
    answer_in_words: Any = None
    answer_starts_ticket_work: Any = None
    ask_ticket_pk: Any = None
    branch_name: Any = None
    cold_review: Any = None
    decision_source_lines: Any = None
    filing_repo_for: Any = None
    open_owner_ask_rows: Any = None
    parent_result_brief: Any = None
    phase_brief_lines: Any = None
    planning_question_recipient: Any = None
    recovered_halts: Any = None
    untrusted_text: Any = None
    validated_extra: Any = None
