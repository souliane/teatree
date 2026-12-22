"""The doctor check RUN — which checks run, in what order, how the verdict aggregates.

The Typer surface (``doctor_app``, ``check``) and the compatibility re-export barrel
stay in :mod:`teatree.cli.doctor.app`, which re-exports :func:`run_doctor_checks` so
every existing ``teatree.cli.doctor.run_doctor_checks`` access path is unchanged. The
individual probes live in the ``checks_*`` modules; this module is the policy that
sequences them.

``run_doctor_checks`` calls its probes by bare name, resolved in THIS module's
globals — a test patching ``teatree.cli.doctor.app.<check>`` patches a name nobody
reads and passes vacuously. ``tests/teatree_cli/doctor/test_runner_module_pin.py``
pins that.
"""

import typer

from teatree.cli.doctor.checks_admission_pressure import (
    _check_box_occupancy,
    _check_drain_lane_starved,
    _check_intake_budget_deadlock,
    _check_merge_brake,
    _check_orphaned_process_groups,
    _check_queue_stall,
    _check_starved_intake_candidates,
)
from teatree.cli.doctor.checks_agent_spawn import _check_agent_spawn_headroom
from teatree.cli.doctor.checks_blank_work_overlays import check_blank_work_overlays, check_overlay_registry
from teatree.cli.doctor.checks_bootstrap import run_bootstrap_checks
from teatree.cli.doctor.checks_bot_push_events import check_bot_push_events
from teatree.cli.doctor.checks_branch_upstream import check_branch_upstreams
from teatree.cli.doctor.checks_browser import _check_browser_ready
from teatree.cli.doctor.checks_checkout_debris import check_checkout_untracked_debris
from teatree.cli.doctor.checks_cold_hooks import (
    _check_cold_hook_settings_readable,
    _check_config_override_tier_healthy,
    _check_hook_orm_reachable,
)
from teatree.cli.doctor.checks_config_drift import _check_config_rows_shadowing_shipped_defaults
from teatree.cli.doctor.checks_container_env import check_deployed_gnupg_home
from teatree.cli.doctor.checks_db_integrity import _check_database_health
from teatree.cli.doctor.checks_dead_ticket_rows import check_dead_ticket_rows
from teatree.cli.doctor.checks_degraded_tuning import _check_no_tuning_value_degraded
from teatree.cli.doctor.checks_environment import (
    _check_configured_review_skills,
    _check_entrypoint_is_primary_clone,
    _check_no_retired_setting_names,
    _check_project_venv_editable_pths,
    _check_skills,
    _check_stale_uv_venv,
    _check_venv_interpreter_is_this_host,
)
from teatree.cli.doctor.checks_escalation import check_escalation_requests
from teatree.cli.doctor.checks_forge_events import check_forge_events
from teatree.cli.doctor.checks_gate_inertness import _check_gates_shipped_inert
from teatree.cli.doctor.checks_identity_wiring import check_identity_wiring
from teatree.cli.doctor.checks_intent import _check_intent_freshness
from teatree.cli.doctor.checks_interpreter_plane import _check_interpreter_plane
from teatree.cli.doctor.checks_loop import (
    _check_aged_sweep_skips,
    _check_dream_consolidation_blocked,
    _check_dream_staleness,
    _check_dream_transcript_visibility,
    _check_intake_pass_incomplete,
    _check_loop_classification_drift,
    _check_loop_presets,
    _check_loop_schedule_liveness,
    _check_marker_jam,
    _check_missing_clear_actor_kind,
    _check_red_own_merge_requests,
    _check_shipped_seed_inertness,
    _check_t3_master_unheld_while_loops_tick,
    _check_unconsumed_merge_clears,
)
from teatree.cli.doctor.checks_mcp import (
    _check_declared_services_configured,
    _check_teatree_mcp_liveness,
    _check_teatree_mcp_registration,
)
from teatree.cli.doctor.checks_metered_lane import check_overlay_harness_agreement
from teatree.cli.doctor.checks_mode_override import _check_mode_override_staleness
from teatree.cli.doctor.checks_notion import _check_notion_credentials
from teatree.cli.doctor.checks_pending_pr import check_pending_pull_requests
from teatree.cli.doctor.checks_provisioning import _check_declared_dependencies_provisioned
from teatree.cli.doctor.checks_readme import _check_readme_staleness
from teatree.cli.doctor.checks_recommendations import _check_recommended_skills
from teatree.cli.doctor.checks_reconciliation import _check_reconciliation_ledger
from teatree.cli.doctor.checks_resources import (
    _check_pyright_lsp_plugin,
    _check_resume_ceiling_reachable,
    _check_root_disk_headroom,
    _check_scratch_sweep_probe,
    _check_tmp_tmpfs_headroom,
    _check_tmp_tmpfs_sizing,
    _check_worker_memory_cap,
    _check_worker_skills_present,
)
from teatree.cli.doctor.checks_reviewing_ledger import check_reviewing_ledger
from teatree.cli.doctor.checks_runtime import (
    _check_clean_exit_restart_loop,
    _check_singletons,
    _check_worker_running,
    _check_worker_singleton_holder,
)
from teatree.cli.doctor.checks_send_proxy import _check_send_proxy_allowlist
from teatree.cli.doctor.checks_session import (
    _check_account_switch,
    _check_agent_skill_models,
    _check_interactive_permission_mode,
    _check_slack_socket_mode,
)
from teatree.cli.doctor.checks_shipping_holds import check_shipping_holds
from teatree.cli.doctor.checks_skill_pins import _check_skill_pin_freshness
from teatree.cli.doctor.checks_skill_supply import _check_dispatched_overlay_skills, _check_skill_source_drift
from teatree.cli.doctor.checks_slack_roundtrip import check_slack_roundtrip
from teatree.cli.doctor.checks_stale_retro_recorded import check_stale_retro_recorded
from teatree.cli.doctor.checks_stranded_prek_patches import check_stranded_prek_patches
from teatree.cli.doctor.checks_sweep_forge import _check_sweep_repos_resolve_a_forge
from teatree.cli.doctor.checks_test_durations import check_test_durations_coverage
from teatree.cli.doctor.checks_ticket_hygiene import _check_ticket_sweep_trend
from teatree.cli.doctor.checks_ticket_state_values import check_unknown_ticket_states
from teatree.cli.doctor.checks_unshipped_work import check_unshipped_work
from teatree.cli.doctor.checks_worktree_health import check_worktree_health
from teatree.cli.doctor.plugin_repair import _ensure_plugin_registered
from teatree.cli.doctor.statusline import check_statusline
from teatree.cli.recommended_authorizations import report_missing_authorizations, verify_shipped_template
from teatree.cli.slack.dm_doctor import check_and_render_dm_ready
from teatree.utils.django_bootstrap import ensure_django


def _optional_tooling_advisories() -> None:
    """Surfacing-only advisories for optional tooling (never gate the exit code).

    WARNs when the operator opted
    into the containerized ``t3`` workflow but a piece the wrapper depends on
    (compose stack, the executable host launcher entry, the docker CLI, a
    non-drifted alias path) is missing — silent inside a
    container and on a host that never opted in. The tmpfs-headroom check WARNs when
    a RAM-backed ``/tmp`` is filling toward ENOSPC (the fill that wedges the box);
    runtime temp is routed to disk and the watchdog trims stale scratch on a cadence.
    INFO-suggests each OPTIONAL provider-specific RECOMMENDED skill when absent
    (the Anthropic-specific vendor architecture skill), offered with its caveat rather
    than installed by default. The skill-pin advisory INFO-suggests a bump for each
    MANDATED skill whose pin its source has moved past, reading the measurement
    ``t3 setup`` recorded so the check itself stays offline, and reporting an absent
    or aged record as UNVERIFIED rather than as agreement.
    (The critical worker gates — skills-present, memory-adequate, and the enabled
    pyright-lsp plugin's langserver being provisioned — are HARD FAILs in
    :func:`run_doctor_checks`, not advisories here.)
    """
    _check_tmp_tmpfs_headroom()
    _check_tmp_tmpfs_sizing()
    _check_scratch_sweep_probe()
    _check_recommended_skills()
    # The other half of the drift gate in `_run_provisioning_gates`: that one asks
    # whether the INSTALL left the pin, this one whether the PIN left its source.
    # It reads `t3 setup`'s recorded measurement rather than the network, so it
    # stays on doctor's offline fast path, and it only ever suggests — a pin may
    # be held deliberately.
    _check_skill_pin_freshness()


def _run_worker_gates() -> bool:
    """The worker-role gates: flock liveness + the CRITICAL skills/memory HARD gates.

    ``_check_worker_running`` warns when the loop is enabled but no worker holds
    the flock. ``_check_worker_skills_present`` / ``_check_worker_memory_cap`` are the
    role-aware HARD FAILs (worker only, else OK) that refuse to let a skill-less or
    OOM-prone worker read as healthy — mirroring the entrypoint's worker startup
    precondition. ``_check_worker_singleton_holder`` is the third HARD FAIL and
    the one a HELD flock hides: the loops tick, the flock is held and the service is Up,
    yet the holder is a process outside the deployment and the deployed worker has never
    run. ``_check_resume_ceiling_reachable`` is the fourth: a cap at/under the governor's
    RESUME floor makes the first brake permanent, which no amount of idling clears.
    ``_check_clean_exit_restart_loop`` is the fifth: a service Docker keeps restarting, which
    the watchdog only ever revives. Each
    runs independently (no short-circuit) so every finding is emitted; returns their AND
    for the caller's ``ok`` aggregation.
    """
    running = _check_worker_running()
    holder = _check_worker_singleton_holder()
    skills = _check_worker_skills_present()
    memory = _check_worker_memory_cap()
    ceiling = _check_resume_ceiling_reachable()
    restart_loop = _check_clean_exit_restart_loop()
    return running and holder and skills and memory and ceiling and restart_loop


def _run_schema_freshness_gates() -> bool:
    """The self-DB schema guard plus its process-side mirror; their AND for ``ok``.

     Django is configured before this runs, so
     the self-DB guard reports the REAL pending-migration state rather than silently
     WARNing on ``ImproperlyConfigured`` and masking a stale runtime self-DB that locks out
     the merge path. ``doctor_check_process_code_freshness`` is the MIRROR reading:
    is a long-running role behind the schema the DB has applied? This
     process cannot answer that about another one — a fresh interpreter's own snapshot is
     always current — so it reads what those roles publish. Both run independently (no
     short-circuit) so neither finding masks the other.
    """
    from teatree.core.gates.schema_guard import doctor_check_process_code_freshness, doctor_check_self_db_migrations

    migrations = doctor_check_self_db_migrations()
    freshness = doctor_check_process_code_freshness()
    return migrations and freshness


def _run_loop_intent_gates() -> bool:
    """The ORM-reading loop/intent checks, grouped to keep ``run_doctor_checks`` lean.

    Every verdict is GATING. Each names a queue, an authority or a posture that rots
    while every other surface reads healthy — which is precisely why a WARN nobody is
    forced to read is the wrong shape for them.

    Loop and shipped-seed posture: ``_check_loop_presets`` (dangling
    preset/loop/schedule refs), ``_check_loop_classification_drift`` (a ``Loop`` row
    disagreeing with the shipped ``[loops.<name>]`` table), ``_check_shipped_seed_inertness``
    (a shipped loop/preset/schedule missing, disabled or not ticking),
    ``_check_aged_sweep_skips`` and ``_check_marker_jam`` (orphaned issue-markers
    stranding the intake budget).

    Queue and capacity posture: ``_check_starved_intake_candidates`` (an issue judged
    admissible every pass and never claimed), ``_check_box_occupancy`` (the factory's
    own agent count beside the WHOLE box's load — every other surface here counts only what
    the factory started, so a box saturated by anything else reads healthy on all of them at
    once) and ``_check_drain_lane_starved`` (its downstream twin: the work already
    admitted is queued and none of it running).

    Silent-freeze posture: ``_check_intent_freshness`` (a consumable intent queue non-empty
    while its consumer is not live), ``_check_intake_budget_deadlock`` (a full
    in-flight budget held entirely by claims going nowhere), ``_check_intake_pass_incomplete``
    (its upstream twin — the budget is free, but the scan never reaches the frontier),
    ``_check_loop_schedule_liveness`` (a loop whose chain was dropped keeps a recent
    anchor, so it reads healthy while nothing will ever fire it again),
    ``_check_t3_master_unheld_while_loops_tick`` (the inverse — the chains fire, but
    the ``t3-master`` lease no reactive cycle runs without is unheld),
    ``_check_unconsumed_merge_clears`` (an authorisation to merge a reviewed diff that
    nothing executed) and ``_check_sweep_repos_resolve_a_forge`` (a swept repo whose
    forge no ``owned_repos`` declaration names, refused every tick while the report reads
    clean).

    Two readings stay surfacing-only, their verdicts discarded, because each names an
    unknown rather than a fault: ``_check_orphaned_process_groups`` (a process group
    whose leader is gone keeps its members runnable, the surplus ``_check_box_occupancy`` can
    only report) and the metered-lane reading ``check_overlay_harness_agreement``
    (overlays disagree on their harness, so the ONE whole-box probe describes only the lane the
    global provider pin names).

    Collected into a list before the ``all``, so every check runs and no early failure can
    mask a later one's finding.
    """
    _check_orphaned_process_groups()
    check_overlay_harness_agreement()
    verdicts = [
        _check_loop_presets(),
        _check_loop_classification_drift(),
        _check_shipped_seed_inertness(),
        _check_aged_sweep_skips(),
        _check_red_own_merge_requests(),
        _check_marker_jam(),
        _check_box_occupancy(),
        _check_starved_intake_candidates(),
        _check_drain_lane_starved(),
        _check_merge_brake(),
        _check_queue_stall(),
        _check_intent_freshness(),
        _check_intake_budget_deadlock(),
        _check_intake_pass_incomplete(),
        _check_loop_schedule_liveness(),
        _check_t3_master_unheld_while_loops_tick(),
        _check_unconsumed_merge_clears(),
        _check_missing_clear_actor_kind(),
        _check_sweep_repos_resolve_a_forge(),
    ]
    return all(verdicts)


def _check_claude_session_posture() -> bool:
    """The Claude-session checks: account-switch recovery, then permission posture.

    Grouped because both read the operator's live Claude session rather than
    teatree's own state, and both must run AFTER ``ensure_django`` — the
    account-switch probe builds messaging backends through the overlay factory to
    live-probe connector reachability once the cache is invalidated. Only the
    account-switch half can hard-FAIL; the permission-mode half advises and its
    return value is deliberately discarded, so it cannot become a gate by accident.
    """
    ok = _check_account_switch()
    _check_interactive_permission_mode()
    return ok


def _check_enabled_but_unprovisioned() -> bool:
    """The "enabled but not provisioned → FAIL" family.

    A dependency the operator ENABLED but nothing installed reads as configured while
    silently doing nothing: a ``review_skill`` naming an absent SKILL.md, or the
    ``pyright-lsp`` plugin enabled without its ``pyright-langserver`` binary (the
    LSP never starts). ``_check_declared_dependencies_provisioned`` is the GENERAL gate
    over the same class — it enumerates every mandate from the declaration
    surfaces, so a newly mandated skill / binary / integration is covered with no change
    here. All HARD-FAIL, and each runs independently (no short-circuit) so every finding
    is emitted; returns their AND. The review-skill check reads the ConfigSetting store,
    so the caller runs this after :func:`ensure_django`.

    The two skill-supply gates extend the family to the OVERLAY's own declaration
    surfaces, which none of the readers above can see: the per-phase dispatch map (a
    stage skill that resolves to nothing loads nothing and warns into a log), and the
    source clone an installed skill was copied from (a copy cannot announce that a
    merged fix moved past it). Both read overlay config, so they too run after
    ``ensure_django``.

    The Notion gate is the same shape over a CREDENTIAL: an overlay declaring a
    ``notion_token_pass_key`` has enabled Notion, and until this ran a box with no
    token reported healthy right up to the first read that failed at point of use.
    """
    declared = _check_declared_dependencies_provisioned()
    review_skills = _check_configured_review_skills()
    pyright_lsp = _check_pyright_lsp_plugin()
    dispatched_skills = _check_dispatched_overlay_skills()
    skill_drift = _check_skill_source_drift()
    notion = _check_notion_credentials()
    send_proxy = _check_send_proxy_allowlist()
    return declared and review_skills and pyright_lsp and dispatched_skills and skill_drift and notion and send_proxy


def _run_daily_advisories() -> None:
    """Post-ensure_django surfacing-only daily advisories — never gate the exit code.

    The idle-time dream-distiller staleness alarm + its transcript-
    visibility companion, and the reconciliation ledger — a daily set of end-to-end outcome assertions (park
    spin, cost-per-delivery, dead-ticket spend, loop freeze, vacuous eval gates, halt
    count, open-question age, duplicate execution) checked against production telemetry
    and DM'd loud to the owner via the notify seam under a per-day idempotency key (so
    the watchdog's frequent doctor runs fire at most one DM per finding per day), plus
    the ticket-sweep changed-count trend (threshold-free by design).
    The ORM readers run after ``ensure_django``; every check is surfacing-only, so
    its return value is deliberately discarded and none can redden the exit code.
    """
    _check_dream_staleness()
    _check_dream_transcript_visibility()
    _check_reconciliation_ledger()
    _check_ticket_sweep_trend()
    _check_readme_staleness()


def _run_config_posture_advisories() -> None:
    """Post-ensure_django advisories over teatree's OWN configuration rows — never gate.

    Four readings of the same question, "is the box configured the way anyone thinks it is":

    *   A no-expiry mode override that has sat past the staleness threshold,
        silently masking whichever loops it forces off the whole time.
    *   Every stored ``ConfigSetting`` row whose value differs from the shipped
        default, i.e. a row still shadowing a default that has since moved underneath it.
    *   Every gated feature that is off in every scope and whose declared evidence
        observable is empty, i.e. a gate merged, reviewed, tested and never once fired.
    *   a repo two overlays both claim while configuring its guard rails differently, so
        which overlay's rails apply is decided by whichever answers first.

    All four read the ORM, so this runs after ``ensure_django``; all four are
    surfacing-only, so their return values are deliberately discarded and none can redden
    the exit code. Grouped for the same reason :func:`_run_daily_advisories` is — to keep
    :func:`run_doctor_checks` inside its statement budget rather than growing a flat list.
    """
    _check_mode_override_staleness()
    _check_config_rows_shadowing_shipped_defaults()
    _check_gates_shipped_inert()


def _run_advisory_finalisers(*, repair: bool) -> None:
    """Surfacing-only passes that never gate the exit code.

    ``repair`` reaches the plugin-registration pass because it WRITES: a plain run
    reports the drift and touches nothing, honouring ``--repair``'s own promise that
    "a plain run never mutates" — this pass used to rewrite the operator's
    ``~/.claude/settings.json`` on every session start regardless.
    """
    _check_singletons()
    report_missing_authorizations(typer.echo)
    _ensure_plugin_registered(repair=repair)


def _run_mcp_checks() -> bool:
    """The teatree MCP server and the services it serves; ``False`` when any of them hard-FAILs.

    `_check_teatree_mcp_registration` is structural and advisory. The declared-services
    check FAILs a service an overlay needs that teatree holds no credentials for. The
    exercising liveness check is authoritative and runs last: it spawns the registered
    `t3 mcp serve` and hard-FAILs when it is not usable, naming the cause (stale tool env /
    unreachable control DB / startup over the handshake budget) and the remedy.
    """
    _check_teatree_mcp_registration()
    ok = _check_declared_services_configured()
    return _check_teatree_mcp_liveness() and ok


def run_doctor_checks(*, repair: bool = False, slack_roundtrip: bool = False) -> bool:
    """Run every doctor check; return ``False`` if any hard-FAILs.

    The pure-boolean core the ``check`` command turns into the process exit code.
    Direct callers — ``_doctor_default`` and the ``--json`` surface — reuse it so
    the pass/fail verdict is computed in exactly one place. ``slack_roundtrip``
    turns on the deep live-``auth.test`` mode of the Slack round-trip gate.
    """
    try:
        import django  # noqa: F401 — deferred: Django import at call time; re-export

        import teatree.core  # noqa: F401 — deferred: keeps CLI startup light; re-export
    except ImportError as exc:
        typer.echo(f"FAIL  Import check: {exc}")
        return False

    # ``check`` is a plain Typer command in the Django-free CLI group, so Django is
    # not configured on entry: configure it before the first check, which reads the database.
    ensure_django()
    # Required tools are no longer a list here: they are declared in pyproject's
    # [tool.teatree.provisioning] required_binaries and gated by the general
    # provisioning check inside _check_enabled_but_unprovisioned below.
    ok = True
    # First, and exit-code gating: a database that is unreachable or unmigrated cannot record work,
    # so every green result below it would be reporting on a box that persists nothing.
    ok = all((_check_database_health(), _check_no_tuning_value_degraded())) and ok
    ok = _check_entrypoint_is_primary_clone() and ok
    ok = _check_no_retired_setting_names() and ok
    ok = check_forge_events() and ok
    # The host's own settings stay advisory (they are the operator's), but teatree's
    # SHIPPED template is teatree's to get right: a recommendation absent from it
    # seeds every container starved of the rule the advisory below is about to nag for.
    ok = verify_shipped_template(typer.echo) and ok
    ok = _check_skills() and ok
    # The configured review skills (review_skill / architectural_review_skill)
    # must resolve to an installed SKILL.md. Runs after ensure_django() above — it
    # reads the effective ConfigSetting-store values, whose DB tier is live only
    # once Django is configured.
    # The "enabled but not provisioned → FAIL" gates —
    # a configured-but-absent review skill, or the pyright-lsp plugin enabled without
    # its `pyright-langserver` binary (the LSP then silently never starts). Runs after
    # ensure_django() above: the review-skill check reads the ConfigSetting store.
    ok = _check_enabled_but_unprovisioned() and ok
    # Three hard FAILs over teatree's own durable rows — a registered worktree that is
    # no longer a checkout, a PR owed since a deferral the drain cannot discharge, and a
    # dream pass whose success marker has been withheld for weeks (it says so in
    # a WARN line the daily advisories discard, so nothing else makes it visible). The
    # last two are advisory and always pass: the capture pass records what a
    # checkout held that exists nowhere else, and this is the surface that makes
    # those rows visible with an age; the prek-patch one reads a cache rather
    # than a row, because a pre-commit stash whose restore failed leaves the tree clean,
    # so nothing but the saved patch records that the work ever existed. Nothing reaps
    # either, so without a surface nobody looks. The next is the same shape one
    # level out — a committed artifact rather than a row: a durations file that lags the
    # suite still splits the shard matrix, just blindly, and surfaces here rather than as
    # a shard timeout reddening a PR whose diff could not have caused it. The
    # last one is a clone's git config rather than an artifact: a branch tracking someone
    # else's ref leaves push.default's unchosen default as the only thing aiming a routine
    # push away from main. One more durable-row FAIL sits alongside the first three:
    # a review phase task that reached ``completed`` carrying no attempt at all ran nothing,
    # so the PR it "reviewed" keeps whatever stale verdict was binding it — found
    # until now only by hand-querying the control DB. A ninth is none of the above: not a
    # stale row, not a stale artifact, but untracked content sitting IN the checkout itself —
    # a repo-root-scanning gate (`ty-check`) still reads it and can fail on stale code inside,
    # found when a periodic review's own leftover snapshot broke `t3 tool verify-gates` weeks
    # after it was written with nothing surfacing it in between. A tenth watches the one
    # non-terminal state `_SETTLED_STATES` excludes on purpose: RETRO_RECORDED is in flight,
    # not settled, but a failed/never-dispatched retro worker leaves it there with nothing
    # else flagging the stall. An eleventh fails on a ticket value no live state
    # accepts — the rename has no dual-read shim. The tuple calls all eleven before
    # ``all`` short-circuits, so no finding masks another.
    ok = (
        all(
            (
                check_worktree_health(),
                check_blank_work_overlays(),
                check_overlay_registry(),
                check_pending_pull_requests(),
                check_escalation_requests(),
                check_reviewing_ledger(),
                _check_dream_consolidation_blocked(),
                check_unshipped_work(),
                check_dead_ticket_rows(),
                check_shipping_holds(),
                check_stale_retro_recorded(),
                check_unknown_ticket_states(),
                check_stranded_prek_patches(),
                check_test_durations_coverage(),
                check_branch_upstreams(),
                check_checkout_untracked_debris(),
            )
        )
        and ok
    )
    ok = all(
        [
            _check_stale_uv_venv(),
            _check_venv_interpreter_is_this_host(),
            _check_project_venv_editable_pths(),
            _check_interpreter_plane(),
            ok,
        ]
    )
    ok = check_deployed_gnupg_home() and ok
    ok = _check_agent_skill_models() and ok
    # The hooks read settings through a DIFFERENT interpreter than the CLI, so a
    # store the CLI reads fine can be unreadable to every cold-hook gate. Runs after
    # ensure_django() above: it compares the hook's answer against the Django-side one.
    # Beside it: a runtime ConfigSetting read fault resolves every gate to a
    # shipped default and says so only in a worker log. The resolver records it beside the
    # control DB; this is the surface that makes an operator see it. The tuple calls all three
    # before ``all`` short-circuits, so an unreadable-store FAIL never masks a degraded-tier
    # or ORM-reachability FAIL — these are different faults with different remedies.
    ok = (
        all((_check_cold_hook_settings_readable(), _check_config_override_tier_healthy(), _check_hook_orm_reachable()))
        and ok
    )
    # The same shape one layer up: the settings READ fine and say the deployment knows neither
    # who may review its merges nor whose credential opens its MRs. Both are invisible until a
    # merge is refused or an MR's author is read by hand, so this one hard-FAILs.
    ok = all((check_identity_wiring(), check_bot_push_events())) and ok
    # Verify the Claude Code statusLine block: present, absolute path, executable target — a missing
    # block WARNs, a relative or non-executable one hard-FAILs.
    ok = check_statusline() and ok

    # The two schema-freshness gates, grouped so run_doctor_checks stays lean — the same
    # shape as the worker and loop-intent groups above.
    ok = _run_schema_freshness_gates() and ok

    # Worker-role gates: flock liveness (advisory) + the CRITICAL skills-present
    # and memory-adequate HARD FAILs (role-aware no-ops off the worker). See
    # :func:`_run_worker_gates` — each is evaluated independently so every finding shows.
    ok = _run_worker_gates() and ok

    # Root-filesystem headroom: role-independent and percent-shaped, so a
    # box on a trajectory to full is named long before the absolute-GB scanner
    # thresholds fire. CRITICAL hard-FAILs — a full disk stops every other subsystem.
    ok = _check_root_disk_headroom() and ok

    # Agent-spawn headroom: argv+envp against ARG_MAX, the budget whose
    # exhaustion kills a dispatch at execve with no partial degradation.
    ok = _check_agent_spawn_headroom() and ok

    # Optional-tooling advisories (containerized-t3 wiring) — all
    # surfacing-only, never gating the exit code.
    _optional_tooling_advisories()

    # Self-heal: the hard-FAIL silent-freeze detectors —
    # dead compose containers, a free worker flock over overdue loop work, a
    # stranded headless task, a stale loop timer, an unrunnable interactive task
    # under headless runtime, a failed task on a live ticket, a drifted runtime
    # clone. These flip the exit code the watchdog container keys on.
    from teatree.cli.doctor.self_heal import run_self_heal_checks

    ok = run_self_heal_checks() and ok

    # The ORM-reading loop/intent advisories, grouped so run_doctor_checks stays lean.
    # Runs post-ensure_django (all read the ORM); returns the intent-freshness gating
    # verdict for the caller's `ok` aggregation.
    ok = _run_loop_intent_gates() and ok

    # Fresh-box bootstrap-hardening gates: git hooks never installed; a stale
    # small-box provision_max_concurrency pin carried onto a bigger host
    # (entrypoint-seeded pins auto-cleared ONLY under --repair; an operator pin is
    # WARNed, never deleted); host ~/.claude/settings.json drifted from the committed
    # template (WARN). Post-ensure_django — the concurrency autofix reads the ORM.
    ok = run_bootstrap_checks(repair=repair) and ok

    # Clone currency: FAIL per stale clone; WARN, never gating, per clone it could not read.
    from teatree.cli.doctor.known_repos import collect_repos
    from teatree.core.gates.clone_guard import doctor_check_clone_currency

    ok = doctor_check_clone_currency(collect_repos()) and ok

    # Post-ensure_django, surfacing-only daily advisories, grouped to keep
    # run_doctor_checks lean: the dream-distiller staleness/transcript alarms
    # and the reconciliation ledger. None gate the exit code.
    _run_daily_advisories()

    # Surfacing-only advisories over teatree's own configuration rows: the stale mode
    # override and the stored rows still shadowing a shipped default.
    # Both read the ORM, so they run post-ensure_django; neither gates the exit code.
    _run_config_posture_advisories()

    # Slack Socket Mode readiness. Extends the Slack scope
    # auto-management to the app-level (xapp-) token + socket-mode manifest: it
    # reports and auto-fixes (via apps.manifest.update) where the Slack API allows,
    # and surfaces a single actionable message for the one thing Slack cannot
    # self-provision — minting the app-level token. Surfacing-only (never gates the
    # exit code): Slack is optional and must never become mandatory.
    _check_slack_socket_mode()

    # Slack DM-readiness. Fail-loud diagnosis of an overlay declaring
    # messaging_backend=slack that still cannot message/read its owner: a no-op
    # backend (tokens missing), an empty slack_user_id, or an unprovisioned DM
    # channel. Runs after ``ensure_django`` because it builds messaging backends
    # via the overlay factory. Surfacing-only (never gates the exit code): Slack
    # is optional and must never become mandatory.
    check_and_render_dm_ready()

    # Slack round-trip comms: the "reacts-but-never-answers" detector. When
    # a Slack backend is configured, actively verify the FULL loop — outbound egress
    # resolves, the owner id resolves (the empty-string headless bug), the listener
    # is live, the inbox answer loop is enabled+unmasked with a worker draining it,
    # and no real message sits reacted-👀 but unanswered. Unlike the surfacing-only
    # DM-readiness check above, THIS gates the exit code: a silent round-trip break
    # must be a doctor FAILURE, not a surprise. `--slack-roundtrip` adds a live
    # auth.test. A silent no-op with no Slack-backed overlay (Slack stays optional).
    ok = check_slack_roundtrip(deep=slack_roundtrip) and ok

    ok = _check_claude_session_posture() and ok

    # The browser gate follows the MCP checks: their skew repair is what restores a missing Playwright.
    ok = all((_run_mcp_checks(), _check_browser_ready(repair=repair))) and ok

    _run_advisory_finalisers(repair=repair)

    if ok:
        typer.echo("All checks passed")
    return ok
