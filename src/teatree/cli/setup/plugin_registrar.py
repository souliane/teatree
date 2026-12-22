"""Claude Code plugin registration (``t3`` and ``pyright-lsp``) for ``t3 setup``."""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import typer

from teatree.llm.claude_settings_template import (
    MARKETPLACE_NAME,
    PLUGIN_ID,
    PLUGIN_NAME,
    HookEntry,
    factory_hook_settings,
)
from teatree.utils.durable_file import write_durably
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

_PYRIGHT_MARKETPLACE = "claude-plugins-official"
_PYRIGHT_MARKETPLACE_SOURCE = "anthropics/claude-plugins-official"
_PYRIGHT_PLUGIN_NAME = "pyright-lsp"
_PYRIGHT_PLUGIN_ID = f"{_PYRIGHT_PLUGIN_NAME}@{_PYRIGHT_MARKETPLACE}"
# The binary the enabled plugin execs; provisioned from the npm ``pyright`` package
# into ``~/.local`` (a user-writable prefix on PATH) so no root/global write is needed.
_PYRIGHT_LANGSERVER = "pyright-langserver"

# Bound for a ``claude plugin`` CLI call — it clones + validates the remote
# marketplace / plugin, so an unreachable network must time out and continue
# rather than hang setup.
PLUGIN_CLI_TIMEOUT_S = 120
# ``npm install`` fetches + builds the package; a longer bound than the CLI calls.
_NPM_INSTALL_TIMEOUT_S = 300


class ClaudeConfigUnreadableError(RuntimeError):
    """A Claude config file exists but could not be read as a JSON object.

    Distinct from "absent" on purpose: every caller writes the parsed mapping
    straight back, so degrading an unreadable file to ``{}`` would overwrite the
    operator's live ``settings.json`` (hooks, permissions, env) with the two keys
    this module manages.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(
            f"{path} exists but is not a readable JSON object — refusing to rewrite it. "
            f"Fix or move the file, then re-run `t3 setup`."
        )


def _read_json(path: Path) -> dict:
    """Parse *path* as a JSON object, or ``{}`` when it does not exist."""
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ClaudeConfigUnreadableError(path) from exc
    if not isinstance(loaded, dict):
        raise ClaudeConfigUnreadableError(path)
    return loaded


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _settings_path() -> Path:
    """Return the resolved settings.json path (follows symlinks)."""
    path = Path.home() / ".claude" / "settings.json"
    return path.resolve() if path.is_file() else path


def _set_enabled_plugin(plugin_id: str) -> bool:
    """Ensure ``plugin_id`` is enabled in settings.json; return True when it changed."""
    resolved = _settings_path()
    data = _read_json(resolved)
    plugins = data.setdefault("enabledPlugins", {})
    if plugins.get(plugin_id) is True:
        return False
    plugins[plugin_id] = True
    _write_json(resolved, data)
    return True


def _plugin_enabled(plugin_id: str) -> bool:
    """True when ``plugin_id`` is enabled in the managed settings.json."""
    enabled = _read_json(_settings_path()).get("enabledPlugins", {})
    return isinstance(enabled, dict) and enabled.get(plugin_id) is True


def _plugin_installed(plugin_id: str) -> bool:
    """True when ``plugin_id`` has an installed_plugins.json entry with a live ``installPath``."""
    plugins = _read_json(Path.home() / ".claude" / "plugins" / "installed_plugins.json").get("plugins", {})
    entries = plugins.get(plugin_id) if isinstance(plugins, dict) else None
    if not (isinstance(entries, list) and entries):
        return False
    first = entries[0]
    install_path = first.get("installPath") if isinstance(first, dict) else None
    return isinstance(install_path, str) and bool(install_path) and Path(install_path).is_dir()


def write_factory_hooks(repo: Path) -> bool:
    """Put the hook set rooted at *repo* in the managed settings.json, replacing its earlier copy and no other hook."""
    tree = repo.resolve()
    try:
        resolved = _settings_path()
        data = _read_json(resolved)
        merged = _merged_hooks(data.get("hooks"), factory_hook_settings(tree)["hooks"], f"{tree}/hooks/scripts/")
        if data.get("hooks") != merged:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            mode = resolved.stat().st_mode & 0o777 if resolved.exists() else 0o600
            write_durably(resolved, json.dumps({**data, "hooks": merged}, indent=2) + "\n", mode=mode)
    except (ClaudeConfigUnreadableError, OSError, ValueError, TypeError) as exc:
        typer.echo(f"WARN  {exc} The factory hook set was not registered.")
        return False
    typer.echo(f"OK    Factory hook set registered (tree: {tree}).")
    return True


def _merged_hooks(current: object, ours: dict[str, list[HookEntry]], scripts: str) -> dict[str, list[object]]:
    if current is not None and not isinstance(current, dict):
        msg = f"the settings 'hooks' value is a {type(current).__name__}, not an object"
        raise TypeError(msg)
    merged: dict[str, list[object]] = {}
    for event, entries in (current or {}).items():
        if not isinstance(entries, list):
            msg = f"the settings 'hooks' entry for {event} is a {type(entries).__name__}, not a list"
            raise TypeError(msg)
        if kept := [entry for entry in entries if not _runs_only(entry, scripts)]:
            merged[event] = kept
    for event, entries in ours.items():
        merged[event] = [*merged.get(event, []), *entries]
    return merged


def _runs_only(entry: object, scripts: str) -> bool:
    hooks = entry.get("hooks") if isinstance(entry, dict) else None
    if not isinstance(hooks, list) or not hooks:
        return False
    return all(isinstance(hook, dict) and str(hook.get("command", "")).startswith(scripts) for hook in hooks)


class PluginRegistrar:
    """Register the t3 plugin + marketplace pointing at the local main clone."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def install(self) -> bool:
        """Register the t3 plugin pointing directly at the local main clone.

        Uses the same ``installed_plugins.json`` format as marketplace-installed
        plugins so Claude Code treats it identically (namespaced skills, visible
        in ``claude plugin list``).  The ``installPath`` points directly at the
        main clone — no cache copy, always live.

        An unreadable existing config is reported and SKIPPED, never rewritten:
        the operator's own file is worth more than this registration.
        """
        try:
            self._register_marketplace()
            self.register_installed()
            self.enable()
        except ClaudeConfigUnreadableError as exc:
            typer.echo(f"WARN  {exc} Plugin registration skipped; setup continues.")
            return False
        typer.echo(f"OK    Plugin {PLUGIN_ID} registered (installPath: {self.repo.resolve()}).")
        return True

    def register_installed(self) -> None:
        """Register t3 in installed_plugins.json with installPath pointing to the main clone."""
        plugins_json = Path.home() / ".claude" / "plugins" / "installed_plugins.json"
        data = _read_json(plugins_json)
        data.setdefault("version", 2)
        plugins = data.setdefault("plugins", {})

        target = str(self.repo.resolve())
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        existing = plugins.get(PLUGIN_ID, [])
        if existing and existing[0].get("installPath") == target:
            return

        plugins[PLUGIN_ID] = [
            {
                "scope": "user",
                "installPath": target,
                "version": "local",
                "installedAt": existing[0].get("installedAt", now) if existing else now,
                "lastUpdated": now,
            },
        ]
        _write_json(plugins_json, data)

    @staticmethod
    def enable() -> None:
        """Ensure the t3 plugin is enabled in settings.json."""
        resolved = _settings_path()
        data = _read_json(resolved)
        plugins = data.setdefault("enabledPlugins", {})
        if plugins.get(PLUGIN_ID) is True:
            return
        plugins[PLUGIN_ID] = True
        _write_json(resolved, data)

    def ensure_marketplace_symlink(self) -> None:
        """Create ``plugins/t3 -> ..`` inside the repo for marketplace source resolution."""
        plugins_dir = self.repo / "plugins"
        link = plugins_dir / PLUGIN_NAME
        if link.is_symlink():
            return
        plugins_dir.mkdir(exist_ok=True)
        link.symlink_to("..")

    def _register_marketplace(self) -> None:
        """Ensure the plugin's marketplace is registered in known_marketplaces.json."""
        self.ensure_marketplace_symlink()
        marketplaces_json = Path.home() / ".claude" / "plugins" / "known_marketplaces.json"
        data = _read_json(marketplaces_json)
        target = str(self.repo.resolve())
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        existing = data.get(MARKETPLACE_NAME, {})
        if existing.get("installLocation") == target:
            return

        data[MARKETPLACE_NAME] = {
            "source": {"source": "directory", "path": target},
            "installLocation": target,
            "lastUpdated": now,
        }
        _write_json(marketplaces_json, data)


class PyrightPluginRegistrar:
    """Register + enable the external ``pyright-lsp`` plugin for live type diagnostics.

    Unlike :class:`PluginRegistrar` — which writes the plugin JSON directly for the
    LOCAL ``souliane`` marketplace clone — ``pyright-lsp`` lives in the remote
    ``anthropics/claude-plugins-official`` marketplace, whose on-disk cache is a git
    clone Claude Code manages. Registration therefore goes through the ``claude
    plugin`` CLI (the same mechanism Claude Code itself uses): ``marketplace add``
    clones + validates the marketplace, ``install`` clones the plugin into the cache
    and enables it. Both are idempotent. Offline-safe: an unreachable marketplace
    WARNs and returns ``False`` (setup continues) rather than aborting — matching the
    other best-effort setup steps.

    The plugin gives factory agents LIVE pyright type diagnostics while coding, so a
    type error surfaces in-session instead of only at CI. Its language server
    (``pyright-langserver``, npm ``pyright``) must be on PATH for the plugin to start;
    :meth:`ensure_langserver` provisions it, and ``t3 doctor`` HARD-FAILs when the
    plugin is enabled but the binary is missing.
    """

    def install(self) -> bool:
        """Register + enable ``pyright-lsp`` via the ``claude plugin`` CLI (idempotent, offline-safe)."""
        try:
            return self._install()
        except ClaudeConfigUnreadableError as exc:
            typer.echo(f"WARN  {exc} pyright-lsp registration skipped; setup continues.")
            return False

    def _install(self) -> bool:
        """The registration body — see :meth:`install` for the contract."""
        if _plugin_installed(_PYRIGHT_PLUGIN_ID):
            _set_enabled_plugin(_PYRIGHT_PLUGIN_ID)
            typer.echo(f"OK    Plugin {_PYRIGHT_PLUGIN_ID} already registered — enabled.")
            return True
        claude = shutil.which("claude")
        if claude is None:
            typer.echo("WARN  `claude` not on PATH — skipped pyright-lsp plugin registration; setup continues.")
            return False
        if not self._run_claude(claude, "plugin", "marketplace", "add", _PYRIGHT_MARKETPLACE_SOURCE):
            typer.echo(
                f"WARN  Could not add the {_PYRIGHT_MARKETPLACE} marketplace (offline?) — "
                "pyright-lsp skipped; setup continues.",
            )
            return False
        if not self._run_claude(claude, "plugin", "install", _PYRIGHT_PLUGIN_ID):
            typer.echo("WARN  Could not install pyright-lsp (offline?) — skipped; setup continues.")
            return False
        _set_enabled_plugin(_PYRIGHT_PLUGIN_ID)
        typer.echo(f"OK    Plugin {_PYRIGHT_PLUGIN_ID} registered + enabled for live pyright diagnostics.")
        return True

    @staticmethod
    def ensure_langserver() -> bool:
        """Provision ``pyright-langserver`` when the enabled plugin's binary is missing.

        The enabled plugin execs ``pyright-langserver``; without it on PATH the LSP
        silently never starts and agents get no live type diagnostics. Installs it
        idempotently from the npm ``pyright`` package into ``~/.local`` (a user-writable
        prefix on PATH). A no-op when the plugin is not enabled or the binary is already
        present. Offline-safe: a missing ``npm`` or a failed/timed-out install WARNs and
        continues, matching the other best-effort setup steps. Returns True only when
        the binary is present (already, or after a successful install).
        """
        try:
            enabled = _plugin_enabled(_PYRIGHT_PLUGIN_ID)
        except ClaudeConfigUnreadableError as exc:
            typer.echo(f"WARN  {exc} Cannot tell whether pyright-lsp is enabled; setup continues.")
            return False
        if not enabled:
            return False
        if shutil.which(_PYRIGHT_LANGSERVER) is not None:
            typer.echo(f"OK    {_PYRIGHT_LANGSERVER} already on PATH — skipped npm install.")
            return True
        return PyrightPluginRegistrar._install_langserver()

    @staticmethod
    def _install_langserver() -> bool:
        """npm-install the ``pyright`` package into ``~/.local``; WARN and return False on any failure."""
        npm = shutil.which("npm")
        if npm is None:
            typer.echo(
                f"WARN  `npm` not on PATH — cannot install {_PYRIGHT_LANGSERVER}; the enabled "
                "pyright-lsp LSP will not start. Setup continues."
            )
            return False
        prefix = str(Path.home() / ".local")
        try:
            result = run_allowed_to_fail(
                [npm, "install", "-g", "--prefix", prefix, "pyright"],
                expected_codes=None,
                timeout=_NPM_INSTALL_TIMEOUT_S,
            )
        except (OSError, TimeoutExpired):
            typer.echo(f"WARN  `npm install` for pyright did not run — {_PYRIGHT_LANGSERVER} missing; setup continues.")
            return False
        if result.returncode != 0:
            typer.echo(
                f"WARN  `npm install -g --prefix {prefix} pyright` failed (offline?) — "
                f"{_PYRIGHT_LANGSERVER} missing; setup continues."
            )
            return False
        typer.echo(f"OK    Installed pyright ({_PYRIGHT_LANGSERVER}) via npm for the pyright-lsp LSP.")
        return True

    @staticmethod
    def _run_claude(claude: str, *args: str) -> bool:
        """Run ``claude <args>`` via the audited wrapper; return True on exit 0.

        ``expected_codes=None`` accepts any exit code (this method judges success on
        the return code itself), so a non-zero exit is a non-fatal ``False`` rather
        than a raise. A timeout or spawn error (``claude`` vanished) is likewise a
        non-fatal ``False`` so an unreachable marketplace never aborts setup.
        """
        try:
            result = run_allowed_to_fail([claude, *args], expected_codes=None, timeout=PLUGIN_CLI_TIMEOUT_S)
        except (OSError, TimeoutExpired):
            return False
        return result.returncode == 0
