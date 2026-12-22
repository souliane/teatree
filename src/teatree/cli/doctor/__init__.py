"""``t3 doctor`` — smoke-test hooks, imports, and services (thin package facade).

The ``doctor`` Typer group lives in :mod:`teatree.cli.doctor.app` and the check RUN
in :mod:`teatree.cli.doctor.run_checks`; the :class:`DoctorService` / :class:`IntrospectionHelpers`
services live in :mod:`teatree.cli.doctor.service`; the ``_check_*`` probes live in the
``checks_environment`` / ``checks_runtime`` / ``checks_mcp`` / ``checks_session`` /
``checks_loop`` / ``checks_mode_override`` modules; plugin-registration repair lives in
``plugin_repair``. This ``__init__`` only re-exports the public surface so
``from teatree.cli.doctor import DoctorService`` (and siblings) is unchanged.
"""

from teatree.cli.doctor.app import (
    _CLAUDE_PLUGIN_ID,
    AGENT_SKILL_RUNTIMES,
    DoctorService,
    IntrospectionHelpers,
    PackageNotFoundError,
    _check_account_switch,
    _check_agent_skill_models,
    _check_configured_review_skills,
    _check_declared_dependencies_provisioned,
    _check_dispatched_overlay_skills,
    _check_dream_consolidation_blocked,
    _check_dream_staleness,
    _check_entrypoint_is_primary_clone,
    _check_singletons,
    _check_skill_pin_freshness,
    _check_skill_source_drift,
    _check_skills,
    _check_slack_socket_mode,
    _check_stale_uv_venv,
    _check_teatree_mcp_registration,
    _check_worker_running,
    _check_worker_singleton_holder,
    _do_ensure_plugin_registered,
    _ensure_plugin_registered,
    _read_json_safe,
    _repair_enabled_plugins,
    _repair_installed_plugins,
    _repair_marketplace_json,
    _resolve_main_clone,
    agent_skill_dirs,
    check,
    check_statusline,
    doctor_app,
    run_doctor_checks,
)

__all__ = [
    "AGENT_SKILL_RUNTIMES",
    "_CLAUDE_PLUGIN_ID",
    "DoctorService",
    "IntrospectionHelpers",
    "PackageNotFoundError",
    "_check_account_switch",
    "_check_agent_skill_models",
    "_check_configured_review_skills",
    "_check_declared_dependencies_provisioned",
    "_check_dispatched_overlay_skills",
    "_check_dream_consolidation_blocked",
    "_check_dream_staleness",
    "_check_entrypoint_is_primary_clone",
    "_check_singletons",
    "_check_skill_pin_freshness",
    "_check_skill_source_drift",
    "_check_skills",
    "_check_slack_socket_mode",
    "_check_stale_uv_venv",
    "_check_teatree_mcp_registration",
    "_check_worker_running",
    "_check_worker_singleton_holder",
    "_do_ensure_plugin_registered",
    "_ensure_plugin_registered",
    "_read_json_safe",
    "_repair_enabled_plugins",
    "_repair_installed_plugins",
    "_repair_marketplace_json",
    "_resolve_main_clone",
    "agent_skill_dirs",
    "check",
    "check_statusline",
    "doctor_app",
    "run_doctor_checks",
]
