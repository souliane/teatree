"""``_check_*`` probes for Slack / session identity invoked by `t3 doctor check`.

Each helper is narrow (single concern, single ``typer.echo`` path) and returns
``bool`` for pass/fail aggregation by :func:`teatree.cli.doctor.run_checks.run_doctor_checks`.
"""

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

import typer

if TYPE_CHECKING:
    from teatree.cli.doctor.checks_resources import JsonObject
    from teatree.config.agent_spawn import SkillModelPolicy


def _warn_unrecognised_route_tiers(
    skill: str,
    policy: "SkillModelPolicy",
    unrecognised: Callable[[str], bool],
) -> None:
    if not isinstance(policy, tuple):
        return
    for index, candidate in enumerate(policy):
        # Candidate model IDs belong to each harness's own catalog. A
        # declared tier participates in TeaTree's floor ordering.
        if candidate.tier and unrecognised(candidate.tier):
            typer.echo(
                f"WARN  [agent.skill_models] {skill}[{index}].tier = {candidate.tier!r} "
                "matches no known tier or model id; it will be treated as most-capable. Likely a typo."
            )


def _check_account_switch() -> bool:
    """Detect a mid-session ``/login`` switch and invalidate the caches it leaves stale.

    A switch is recovered here — the backend cache reset and the per-account token health
    expired — so it is reported OK, never FAIL. Crash-proof: any error degrades to a WARN
    so a doctor run never aborts on this check.
    """
    try:
        from teatree.core.account_switch import detect_and_recover_account_switch

        outcome = detect_and_recover_account_switch()
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        typer.echo(f"WARN  Account-switch check crashed: {exc.__class__.__name__}: {exc}")
        return True
    if outcome.switched:
        typer.echo(
            f"OK    Claude account switch recovered ({outcome.previous_fingerprint[:8]}… → "
            f"{outcome.current_fingerprint[:8]}…); backend cache invalidated, token health expired "
            f"({outcome.token_health_rows_expired} row(s)).",
        )
    return True


def _check_agent_skill_models() -> bool:
    """Validate the ``[agent]`` skill-model settings.

    An invalid ``agent_skill_models`` value is a hard FAIL — ``resolve_agent_config``
    raises, and we surface the message. An unrecognised model in any
    ``[agent.skill_models]`` floor is a WARN (it ranks most-capable via
    ``cost.tier_rank``, so it still works, but it is most likely a typo). An absent
    or all-valid config is silently OK.

    The recognition is model-vocabulary-aware: a bare pin passes when it is
    an abstract tier (``frontier``), a shipped tier-model id, a Claude family
    (``opus`` short-name or a dated id), or the operator's OWN ``agent_tier_models``
    value; a provider-prefixed id (anything carrying a ``/`` — ``deepseek/…``,
    ``vendor/…``) is a deliberate non-Claude pin and always passes. Only a
    bare token that is NONE of these (a genuine typo) warns.
    """
    from teatree.agents.model_tiering import known_model_vocabulary
    from teatree.config.agent_spawn import resolve_agent_config
    from teatree.core.cost import FAMILY_TO_TIER

    try:
        cfg = resolve_agent_config()
    except ValueError as exc:
        typer.echo(f"FAIL  Invalid agent_skill_models setting: {exc}")
        return False

    known = known_model_vocabulary() | {value.lower() for value in cfg.tier_models.values()}

    def _unrecognised(model: str) -> bool:
        lowered = model.lower()
        if "/" in lowered:  # a deliberate provider-native pin (vendor/…)
            return False
        if any(family in lowered for family in FAMILY_TO_TIER):  # a Claude family short-name or dated id
            return False
        return lowered not in known

    for skill, floor in cfg.skill_models.items():
        if isinstance(floor, str) and _unrecognised(floor):
            typer.echo(
                f"WARN  [agent.skill_models] {skill} = {floor!r} matches no known tier or model id; "
                "it will be treated as most-capable. Likely a typo."
            )
        _warn_unrecognised_route_tiers(skill, floor, _unrecognised)
    return True


def _check_slack_socket_mode() -> bool:
    """Report + auto-fix Slack Socket Mode readiness per overlay.

    Extends the existing Slack scope auto-management to Socket Mode: for every
    Slack-backed overlay it validates the app-level ``xapp-`` token (present,
    prefixed, carrying ``connections:write``) and auto-fixes the manifest's
    socket-mode flag / events / bot scopes via ``apps.manifest.update`` where the
    app-config token allows. Slack has no API to mint an app-level token, so an
    absent one is surfaced as a single ACTION with its exact URL + ``pass`` slot.

    Surfacing-only: always returns ``True`` so it never gates the overall doctor
    exit code (Slack is optional — it must never become mandatory). Crash-proof:
    any error degrades to a WARN so a doctor run never aborts on this check.
    """
    try:
        from teatree.cli.slack.socket_doctor import check_slack_socket_mode

        outcome = check_slack_socket_mode()
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        typer.echo(f"WARN  Slack Socket Mode check crashed: {exc.__class__.__name__}: {exc}")
        return True
    for finding in outcome.findings:
        typer.echo(f"{finding.level.value:<5} [{finding.overlay}] {finding.message}")
    return True


#: Claude Code's interactive permission mode, read from ``~/.claude/settings.json``.
#: ``auto`` routes every tool call past a model classifier — no prompt on each call,
#: but not blanket approval either. ``bypassPermissions`` allows everything, which is
#: correct for a HEADLESS dispatch (no human is present to approve a write) and a
#: needlessly wide posture for an interactive session where the operator IS present.
_INTERACTIVE_PERMISSION_MODE_KEY = "defaultMode"
_CLASSIFIER_GATED_MODE = "auto"
_ALLOW_ALL_MODE = "bypassPermissions"

#: Modes that hand-approve the long tail of routine tool calls teatree's workflows are
#: made of — worktree creation, test runs, gate scripts, forge reads, DB queries. That
#: friction is exactly what teatree exists to remove, and new operators do not
#: necessarily know ``auto`` exists.
_HAND_APPROVING_MODES = ("default", "acceptEdits", "plan")


def _check_interactive_permission_mode() -> bool:
    """Advise when the interactive session runs wider than it needs to.

    ADVISORY ONLY — always returns ``True``. The mode lives in the operator's own
    Claude Code settings, not in teatree's dispatch options, so teatree can suggest
    but never enforce it. Silent when no mode is configured: an absent key means the
    Claude Code default applies, which is not teatree's business to nag about.

    Changing this reaches the interactive ``t3 agent`` session. Headless lanes pin their own mode: agent dispatch in
    ``ClaudeAgentOptions`` (the SDK emits ``--permission-mode``) and ``t3 agent``
    on its ``-p`` argv. ``tests/teatree_agents/test_runner_least_privilege.py``
    and ``tests/teatree_cli/test_cli_agent.py`` assert those headless pins.
    """
    from teatree.cli.doctor.checks_resources import _read_json_object

    permissions = _read_json_object(Path.home() / ".claude" / "settings.json").get("permissions")
    if not isinstance(permissions, dict):
        return True
    # The cast is load-bearing, not decorative: `isinstance(permissions, dict)` narrows
    # the JSON-value union to `dict[Never, Never]`, so a bare `.get(str)` is a type error.
    mode = cast("JsonObject", permissions).get(_INTERACTIVE_PERMISSION_MODE_KEY)
    if mode == _CLASSIFIER_GATED_MODE:
        typer.echo(
            f"OK    Interactive permission mode is {_CLASSIFIER_GATED_MODE} — each tool call is classifier-gated."
        )
        return True
    if mode == _ALLOW_ALL_MODE:
        typer.echo(
            f"WARN  Interactive permission mode is {_ALLOW_ALL_MODE}, which approves every tool call. "
            f"For a session where you are present, {_CLASSIFIER_GATED_MODE} is the safer default — a model "
            f"classifier approves or denies each call, so you still get an unprompted flow without blanket "
            f"approval. Set permissions.{_INTERACTIVE_PERMISSION_MODE_KEY} in ~/.claude/settings.json. "
            f'(Headless dispatch and `t3 agent "<task>"` pin --permission-mode '
            f"{_ALLOW_ALL_MODE} and are unaffected. Interactive `t3 agent` inherits defaultMode.)",
        )
        return True
    if mode is None or mode in _HAND_APPROVING_MODES:
        configured = f"is {mode}" if mode is not None else "is unset (the Claude Code default applies)"
        typer.echo(
            f"WARN  Interactive permission mode {configured}, so you hand-approve the routine tool "
            f"calls teatree's workflows run on. Enable auto-mode: /config -> permission mode "
            f"{_CLASSIFIER_GATED_MODE} (or set permissions.{_INTERACTIVE_PERMISSION_MODE_KEY} to "
            f'"{_CLASSIFIER_GATED_MODE}" in ~/.claude/settings.json). Advisory — teatree never '
            f"changes your permissions posture for you.",
        )
    return True
