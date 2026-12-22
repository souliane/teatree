"""``t3 doctor``'s Typer surface, and the compatibility re-export barrel.

The check RUN — :func:`run_doctor_checks` and its grouping helpers — lives in
:mod:`teatree.cli.doctor.run_checks` and is re-exported here; patch its probes
on THAT module, never this one. The :class:`DoctorService` /
:class:`IntrospectionHelpers` services live in :mod:`teatree.cli.doctor.service`;
the ``_check_*`` probes live in the ``checks_environment`` / ``checks_runtime`` /
``checks_mcp`` / ``checks_session`` / ``checks_loop`` modules. All are re-exported
below so existing ``from teatree.cli.doctor import _x`` /
``teatree.cli.doctor._x`` access paths stay intact.
"""

from importlib.metadata import PackageNotFoundError
from pathlib import Path

import typer

from teatree.cli.doctor.checks_admission_pressure import (
    _check_box_occupancy,
    _check_drain_lane_starved,
    _check_intake_budget_deadlock,
    _check_starved_intake_candidates,
)
from teatree.cli.doctor.checks_bootstrap import _check_provision_concurrency_from_host
from teatree.cli.doctor.checks_cold_hooks import (
    _check_cold_hook_settings_readable,
    _check_config_override_tier_healthy,
    _check_hook_orm_reachable,
)
from teatree.cli.doctor.checks_db_integrity import _check_database_health
from teatree.cli.doctor.checks_dead_ticket_rows import check_dead_ticket_rows
from teatree.cli.doctor.checks_degraded_tuning import _check_no_tuning_value_degraded
from teatree.cli.doctor.checks_environment import (
    _check_configured_review_skills,
    _check_entrypoint_is_primary_clone,
    _check_skills,
    _check_stale_uv_venv,
    _check_venv_interpreter_is_this_host,
)
from teatree.cli.doctor.checks_gate_inertness import _check_gates_shipped_inert
from teatree.cli.doctor.checks_intent import _check_intent_freshness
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
from teatree.cli.doctor.checks_mcp import _check_teatree_mcp_liveness, _check_teatree_mcp_registration
from teatree.cli.doctor.checks_mode_override import _check_mode_override_staleness
from teatree.cli.doctor.checks_notion import _check_notion_credentials
from teatree.cli.doctor.checks_provisioning import _check_declared_dependencies_provisioned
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
from teatree.cli.doctor.checks_runtime import _check_singletons, _check_worker_running, _check_worker_singleton_holder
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
from teatree.cli.doctor.checks_stranded_prek_patches import check_stranded_prek_patches
from teatree.cli.doctor.checks_test_durations import check_test_durations_coverage
from teatree.cli.doctor.checks_unshipped_work import check_unshipped_work
from teatree.cli.doctor.plugin_repair import (
    _do_ensure_plugin_registered,
    _ensure_plugin_registered,
    _read_json_safe,
    _repair_enabled_plugins,
    _repair_installed_plugins,
    _repair_marketplace_json,
    _resolve_main_clone,
)
from teatree.cli.doctor.run_checks import run_doctor_checks
from teatree.cli.doctor.service import (
    _CLAUDE_PLUGIN_ID,
    AGENT_SKILL_RUNTIMES,
    DoctorService,
    IntrospectionHelpers,
    agent_skill_dirs,
)
from teatree.cli.doctor.statusline import check_statusline
from teatree.cli.lazy_group import DOCTOR_HELP
from teatree.cli.recommended_authorizations import authorizations
from teatree.utils.git_containment.drift import Quarantine

doctor_app = typer.Typer(no_args_is_help=False, help=DOCTOR_HELP)
doctor_app.command()(authorizations)

__all__ = (
    "AGENT_SKILL_RUNTIMES",
    "_CLAUDE_PLUGIN_ID",
    "DoctorService",
    "IntrospectionHelpers",
    "PackageNotFoundError",
    "_check_account_switch",
    "_check_aged_sweep_skips",
    "_check_agent_skill_models",
    "_check_box_occupancy",
    "_check_cold_hook_settings_readable",
    "_check_config_override_tier_healthy",
    "_check_configured_review_skills",
    "_check_database_health",
    "_check_declared_dependencies_provisioned",
    "_check_dispatched_overlay_skills",
    "_check_drain_lane_starved",
    "_check_dream_consolidation_blocked",
    "_check_dream_staleness",
    "_check_dream_transcript_visibility",
    "_check_entrypoint_is_primary_clone",
    "_check_gates_shipped_inert",
    "_check_hook_orm_reachable",
    "_check_intake_budget_deadlock",
    "_check_intake_pass_incomplete",
    "_check_intent_freshness",
    "_check_interactive_permission_mode",
    "_check_loop_classification_drift",
    "_check_loop_presets",
    "_check_loop_schedule_liveness",
    "_check_marker_jam",
    "_check_missing_clear_actor_kind",
    "_check_mode_override_staleness",
    "_check_no_tuning_value_degraded",
    "_check_notion_credentials",
    "_check_provision_concurrency_from_host",
    "_check_pyright_lsp_plugin",
    "_check_recommended_skills",
    "_check_reconciliation_ledger",
    "_check_red_own_merge_requests",
    "_check_resume_ceiling_reachable",
    "_check_root_disk_headroom",
    "_check_scratch_sweep_probe",
    "_check_shipped_seed_inertness",
    "_check_singletons",
    "_check_skill_pin_freshness",
    "_check_skill_source_drift",
    "_check_skills",
    "_check_slack_socket_mode",
    "_check_stale_uv_venv",
    "_check_starved_intake_candidates",
    "_check_t3_master_unheld_while_loops_tick",
    "_check_teatree_mcp_liveness",
    "_check_teatree_mcp_registration",
    "_check_tmp_tmpfs_headroom",
    "_check_tmp_tmpfs_sizing",
    "_check_unconsumed_merge_clears",
    "_check_venv_interpreter_is_this_host",
    "_check_worker_memory_cap",
    "_check_worker_running",
    "_check_worker_singleton_holder",
    "_check_worker_skills_present",
    "_do_ensure_plugin_registered",
    "_ensure_plugin_registered",
    "_read_json_safe",
    "_repair_enabled_plugins",
    "_repair_installed_plugins",
    "_repair_marketplace_json",
    "_resolve_main_clone",
    "agent_skill_dirs",
    "check",
    "check_dead_ticket_rows",
    "check_shipping_holds",
    "check_slack_roundtrip",
    "check_statusline",
    "check_stranded_prek_patches",
    "check_test_durations_coverage",
    "check_unshipped_work",
    "doctor_app",
    "run_doctor_checks",
)


@doctor_app.command()
def bad_artifacts_list() -> None:
    """List database snapshots the importer has quarantined."""
    from teatree.utils.bad_artifacts import list_bad

    for path in list_bad():
        typer.echo(path)


@doctor_app.command()
def bad_artifacts_unmark(path: str) -> None:
    """Allow the importer to retry one repaired snapshot."""
    from teatree.utils.bad_artifacts import unmark

    if not unmark(path):
        typer.echo(f"FAIL  {path} was not marked", err=True)
        raise typer.Exit(1)
    typer.echo(f"OK    Unmarked {path}")


@doctor_app.command()
def bad_artifacts_clear() -> None:
    """Allow the importer to retry every quarantined snapshot."""
    from teatree.utils.bad_artifacts import clear_all

    clear_all()
    typer.echo("OK    Cleared bad-artifact marks")


@doctor_app.command()
def git_quarantine_list() -> None:
    """List the checkouts whose git configuration grew while a contained git ran there."""
    for record in Quarantine.records():
        typer.echo(record)


@doctor_app.command()
def git_quarantine_clear(common: str) -> None:
    """Lift one checkout's quarantine (its common git directory, as listed) once its cause is gone."""
    if reason := Quarantine.clear(Path(common)):
        typer.echo(f"FAIL  {reason}", err=True)
        raise typer.Exit(1)
    typer.echo(f"OK    Cleared the quarantine of {common}")


@doctor_app.command()
def check(
    *,
    repair: bool = typer.Option(
        False,
        "--repair",
        help=(
            "Allow doctor to APPLY fixes that mutate state: re-point a relocated/hijacked "
            "t3 editable install, clear a stale entrypoint-seeded "
            "provision_max_concurrency pin, and re-register the t3 Claude plugin. "
            "A plain run never mutates."
        ),
    ),
    slack_roundtrip: bool = typer.Option(
        False,
        "--slack-roundtrip",
        help="Deep Slack round-trip: additionally run a LIVE auth.test per Slack backend.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit findings as JSON for the watchdog container."),
) -> None:
    """Verify imports, required tools, and editable-install sanity."""
    if json_output:
        from teatree.cli.doctor.self_heal import check_as_json

        ok = check_as_json(lambda: run_doctor_checks(repair=repair, slack_roundtrip=slack_roundtrip))
    else:
        ok = run_doctor_checks(repair=repair, slack_roundtrip=slack_roundtrip)
    # Standalone Click discards a command's return value, so the pass/fail bool
    # must be turned into the process exit code here — a `t3 doctor check && …`
    # in CI/hooks and the watchdog's non-JSON path both key on it.
    raise typer.Exit(code=0 if ok else 1)


@doctor_app.callback(invoke_without_command=True)
def _doctor_default(ctx: typer.Context) -> None:
    """Run ``check`` when ``t3 doctor`` is invoked with no subcommand."""
    if ctx.invoked_subcommand is None:
        raise typer.Exit(code=0 if run_doctor_checks(repair=False) else 1)
