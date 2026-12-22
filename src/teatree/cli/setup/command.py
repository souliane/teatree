"""The ``t3 setup`` typer command — coordination only.

The ``run`` callback wires together the composed units
(:class:`~teatree.cli.setup.skill_linker.SkillLinker`,
:class:`~teatree.cli.setup.plugin_registrar.PluginRegistrar`) and the
clone-resolution helpers. Each concern lives in its own sibling module.
"""

from collections.abc import Callable
from pathlib import Path

import typer
from django.core.management import call_command

from teatree.cli.account_switch_recover import recover_account_switch
from teatree.cli.doctor import agent_skill_dirs
from teatree.cli.doctor.checks_notion import report_notion_connections
from teatree.cli.lazy_group import SETUP_HELP
from teatree.cli.setup.apm import strip_apm_hooks
from teatree.cli.setup.clone import find_main_clone, validate_repo
from teatree.cli.setup.git_hooks_installer import GitHooksInstaller
from teatree.cli.setup.mandated_skills import MandatedSkillProvisioner
from teatree.cli.setup.mcp_registrar import McpServerRegistrar
from teatree.cli.setup.plugin_registrar import PluginRegistrar, PyrightPluginRegistrar, write_factory_hooks
from teatree.cli.setup.skill_linker import CORE_EXCLUDED_SKILLS, SkillLinker
from teatree.cli.setup.skill_pin_audit import SkillPinAuditor
from teatree.cli.slack.dm_provisioning import provision_all_overlay_dm_channels
from teatree.cli.slack.provision import slack_provision
from teatree.cli.slack.setup import slack_bot_setup
from teatree.cli.slack.user_token_setup import slack_user_token_setup
from teatree.cli.statusline_script import run_statusline_setup
from teatree.core.skill_sources import demanded_skill_names, install_declared_sources
from teatree.path_helpers import get_data_dir
from teatree.provisioning.skill_clone_install import CloneInstall
from teatree.provisioning.skill_drift import folder_safe_name
from teatree.provisioning.skill_pin import default_record_path
from teatree.provisioning.skills_cli import SkillsCli, SkillsCliError, refresh_inventory_receipt
from teatree.self_install import ensure_self_db_migrated, seed_default_loops
from teatree.skill_support.index import bare_skill_name, harness_skills_dirs, resolve_skill_md
from teatree.skill_support.pin_shadow import SkillPinRefusalError
from teatree.utils.django_bootstrap import ensure_django

setup_app = typer.Typer(
    help=SETUP_HELP,
    invoke_without_command=True,
)


def _assess_dispatched_skills(
    demands: tuple[str, ...],
    source_outcomes: list[CloneInstall],
    *,
    receipt: Path,
    search_dirs: list[Path] | None = None,
) -> bool:
    """Gate actual loadable skills; record clone provenance separately.

    The receipt deliberately contains names only, never clone errors or paths. A
    source can be unavailable while an already-installed skill is still usable.
    """
    directories = search_dirs if search_dirs is not None else harness_skills_dirs()
    missing: list[str] = []
    for name in sorted(set(demands)):
        bare = bare_skill_name(name)
        try:
            body = resolve_skill_md(name, directories) if folder_safe_name(bare) else None
            if body is None or not body.read_text(encoding="utf-8").strip():
                missing.append(name)
        except SkillPinRefusalError as exc:
            typer.echo(f"WARN  {exc}")
            missing.append(name)
        except (OSError, UnicodeError):
            missing.append(name)
    safe_missing = sorted({bare_skill_name(name) for name in missing if folder_safe_name(bare_skill_name(name))})
    # An unsafe name cannot be reported by the boot marker, but still fails ready.
    status = "missing-skills" if missing else "ready"
    provenance = "verified" if all(outcome.verified for outcome in source_outcomes) else "unverified"
    receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt.write_text(
        f"status={status}\nprovenance={provenance}\nmissing={','.join(safe_missing)}\n", encoding="utf-8"
    )
    receipt.chmod(0o600)
    if provenance == "unverified":
        typer.echo("WARN  Declared skill-source provenance is unverified; loadable dispatch skills checked directly.")
    if missing:
        typer.echo(
            f"ERROR {len(missing)} mandatory dispatched skill(s) are not loadable: {', '.join(safe_missing)}", err=True
        )
    return not missing


def _refresh_skill_inventory(path: Path, *, cli: SkillsCli, echo: Callable[[str], None]) -> bool:
    try:
        refresh_inventory_receipt(path, cli=cli)
    except SkillsCliError as error:
        echo(f"WARN  Harness skill inventory could not be refreshed: {error}")
        return False
    echo(f"OK    Harness skill inventory refreshed at {path}.")
    return True


def _reset_strict_skills_marker(path: Path, *, strict: bool) -> None:
    if strict:
        path.unlink(missing_ok=True)


def _complete_strict_skills_setup(path: Path, *, strict: bool, ready: bool) -> None:
    if not strict:
        return
    if not ready:
        typer.echo("ERROR Required agent skills/plugins are incomplete; refusing strict headless setup.", err=True)
        raise typer.Exit(code=1)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text("v1\n", encoding="utf-8")
    path.chmod(0o600)


def _provision_agent_skills(repo: Path, *, skip_plugin: bool) -> bool:
    """Install declared skills and plugins, returning strict readiness."""
    skills_cli = SkillsCli()
    ready = MandatedSkillProvisioner(repo, cli=skills_cli).provision(typer.echo)

    if ready:
        source_outcomes = install_declared_sources(
            cache_root=get_data_dir("skill-sources"),
            demand_names=set(demanded_skill_names()),
            manifest=repo / "apm.yml",
        )
        for outcome in source_outcomes:
            typer.echo(outcome.render())
        dispatch_ready = _assess_dispatched_skills(
            demanded_skill_names(), source_outcomes, receipt=get_data_dir("skills") / "setup-outcome"
        )
        inventory_ready = _refresh_skill_inventory(
            get_data_dir("skills") / "inventory.json",
            cli=skills_cli,
            echo=typer.echo,
        )
        ready = inventory_ready and dispatch_ready
    else:
        typer.echo("WARN  Harness skill source installation and inventory refresh skipped after preflight failure.")

    # Setup is the remote-reading lane for the suggestion-only pin audit. Doctor
    # consumes its recorded result without requiring network access.
    SkillPinAuditor(repo, default_record_path()).audit(typer.echo)

    if skip_plugin:
        return ready

    ready = PluginRegistrar(repo).install() and ready
    ready = write_factory_hooks(repo) and ready
    PyrightPluginRegistrar().install()
    PyrightPluginRegistrar.ensure_langserver()
    McpServerRegistrar(repo).verify()
    return ready


def provision_declared_notion_routing() -> None:
    """Run the ORM-backed route provisioner after setup migrated the self DB."""
    call_command("provision_declared_notion_routing")


def _report_statusline_install(repo: Path) -> None:
    result = run_statusline_setup(repo)
    if result is None:
        typer.echo("WARN  The status-line installer could not run (no bash, or no hooks/scripts/statusline_setup.sh).")
        return
    for line in result.output.splitlines():
        typer.echo(f"OK    {line}")


def _sync_runtime_skill_links(workspace_dir: Path, excluded: list[str], manifest: Path) -> bool:
    """Sync overlay skill symlinks into every plugin-backed runtime; ``False`` when no link could be synced."""
    refused: dict[str, str] = {}
    for label, skills_dir in agent_skill_dirs():
        if not skills_dir.is_dir():
            continue
        linker = SkillLinker(skills_dir, workspace_dir)
        removed = linker.remove_excluded(excluded)
        if removed:
            typer.echo(f"OK    {label}: removed {removed} excluded skill(s).")

        try:
            created, fixed = linker.sync(sync_core=False, manifest=manifest)
        except SkillPinRefusalError as error:
            typer.echo(f"ERROR Skill links were not synced: {error}", err=True)
            return False
        refused.update(linker.refused)
        typer.echo(f"OK    {label}: {created} created, {fixed} fixed (core skills via plugin).")

        broken = linker.clean_broken()
        if broken:
            typer.echo(f"OK    {label}: removed {broken} broken symlink(s).")
    for name, spec in refused.items():
        typer.echo(f"WARN  Overlay skill {name!r} not linked: apm pins it as `{spec}`. Rename the skill or the pin.")
    return True


def _install_checkout_git_config(repo: Path) -> None:
    """Install the per-checkout git config every checkout teatree commits from needs.

    A checkout whose hooks were never installed pushes with the whole local gate
    layer absent (leak gate) and nothing errors.
    The hooks are a per-checkout property, so every checkout is walked.

    Ordering: ``prek_hook.install`` routes through ``run_step``'s optional
    time-box, which imports ``provision_timebox`` -> ``notify`` ->
    ``teatree.core.models`` at call time — Django must already be configured
    (the caller runs ``ensure_django()`` first).
    """
    GitHooksInstaller(repo).install(echo=typer.echo)


@setup_app.callback()
def run(
    ctx: typer.Context,
    *,
    skip_plugin: bool = typer.Option(False, "--skip-plugin", help="Skip Claude plugin registration."),
    strict_agent_skills: bool = typer.Option(
        False,
        "--strict-agent-skills",
        help="Exit non-zero unless required skills, inventory, and the TeaTree plugin are ready.",
    ),
) -> None:
    """Install and configure teatree skills globally.

    Installs declared skill dependencies, syncs skill symlinks, and registers the t3
    plugin for Claude Code. Safe to run from a
    teatree worktree — the main clone is resolved via the worktree's ``.git``
    file so the global install stays anchored to a stable path.
    """
    if ctx.invoked_subcommand is not None:
        return
    strict_agent_skills = strict_agent_skills is True
    skip_plugin = skip_plugin is True
    if strict_agent_skills and skip_plugin:
        message = "--strict-agent-skills cannot be combined with --skip-plugin"
        raise typer.BadParameter(message)
    repo = validate_repo(find_main_clone())
    typer.echo(f"Teatree repo: {repo}")

    # ensure_django() is idempotent; the later call before DM provisioning is a
    # no-op repeat. It must precede _install_checkout_git_config — see that helper.
    ensure_django()
    _install_checkout_git_config(repo)

    settings_json = Path.home() / ".claude" / "settings.json"
    stripped = strip_apm_hooks(settings_json)
    if stripped:
        typer.echo(f"OK    Stripped {stripped} APM-injected hook(s) from settings.json.")

    _report_statusline_install(repo)

    # Ahead of every in-process settings read below: `ConfigSetting` is the DB override
    # tier, and a fresh install has no table for it until this runs — a read before it
    # resolves from defaults AND logs the miss as a real read fault, on the one command
    # every new user runs.
    self_db_unmigrated = ensure_self_db_migrated(quiet=True)

    from teatree.config import clone_root

    skills_ready_marker = get_data_dir("skills") / "ready"
    _reset_strict_skills_marker(skills_ready_marker, strict=strict_agent_skills)
    all_excluded = list(CORE_EXCLUDED_SKILLS)
    # The CLONE root (``~/workspace``) — skill-symlink targets are checked for
    # being under it, not under the per-overlay worktree root.
    workspace_dir = clone_root()

    for _label, skills_dir in agent_skill_dirs():
        skills_dir.mkdir(parents=True, exist_ok=True)

    skill_links_ready = _sync_runtime_skill_links(workspace_dir, all_excluded, repo / "apm.yml")

    agent_skills_ready = _provision_agent_skills(repo, skip_plugin=skip_plugin)

    _complete_strict_skills_setup(
        skills_ready_marker,
        strict=strict_agent_skills,
        ready=agent_skills_ready and skill_links_ready,
    )

    # Per-overlay Slack-bot IM provisioning — open ``conversations.open``
    # once for every Slack-bot overlay in the DB ``overlays`` registry that has no
    # ``slack_dm_channel_id`` cached yet, then persist the resulting channel id back
    # into that registry row. Without this step a freshly-registered per-overlay bot
    # has no IM with the user, ``messaging_from_overlay`` returns a backend that hits
    # ``channel_not_found`` on first DM, and the post silently falls back through
    # whichever bot already had an IM open — conflating per-overlay attribution. Runs
    # after the self-DB migrate so the ``ConfigSetting`` table exists, and behind
    # ``ensure_django()`` — the registry read is an in-process
    # ``ConfigSetting`` ORM read, while the migrate/seed steps are subprocesses that
    # never configure Django in this interpreter.
    # A declared Notion pass-key is a bootstrap route, not an operator override:
    # persist it only when neither DB scope already names one. This makes the DB
    # the effective source after first setup while preserving every explicit pin.
    # Also seed the default loops + prompts so a fresh (or squashed-migration)
    # install has them present. Idempotent (``get_or_create`` by name) and
    # best-effort — it never clobbers an operator-edited row and never aborts setup.
    # The cron is NOT registered here and no tick is started: the seeded rows are
    # config only until the operator opts in.
    if not self_db_unmigrated:
        ensure_django()
        provision_declared_notion_routing()
        provision_all_overlay_dm_channels(echo=typer.echo)
        seed_default_loops()
        # Headless on purpose: this venue's own store and grants, reported; `t3 doctor` is the gate.
        report_notion_connections(typer.echo)

    # Suggest (never apply) the recommended per-user auto-mode authorizations.
    # Teatree ships no classifier whitelist of its own — see
    # ``skills/setup/references/recommended-automode-authorizations.md``.
    from teatree.cli.recommended_authorizations import report_missing_authorizations

    report_missing_authorizations(typer.echo)

    if self_db_unmigrated:
        raise typer.Exit(code=1)

    typer.echo("Done.")


setup_app.command("slack-bot")(slack_bot_setup)
setup_app.command("slack-user-token")(slack_user_token_setup)
setup_app.command("slack-provision")(slack_provision)
setup_app.command("recover-account-switch")(recover_account_switch)
