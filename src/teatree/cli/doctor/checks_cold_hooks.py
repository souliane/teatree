"""``_check_*`` probe for the cold-hook settings store invoked by `t3 doctor check`.

The cold-hook gates do NOT read settings the way the CLI does. `t3` runs from a
uv-tool venv that can import ``teatree``; the hooks run under whatever
``hooks/scripts/run-hook.sh`` picks off ``PATH`` (the first
``python3.13|3.12|3.11|python3``), which on many hosts is a bare system interpreter
with no ``teatree`` installed. Two interpreters, one store — and only one of them
may be able to reach it.

When the hook's reader cannot import ``teatree``, every DB-home flag silently
resolves to its compiled-in default, while ``t3 <overlay> config_setting get``
still reports the stored value the hooks are not using. This probe closes that blind spot by asking the
HOOK's interpreter what it actually resolves, and comparing it against the CLI.
"""

import datetime as dt
import json
import shutil
import subprocess  # noqa: S404 — imported only for the TimeoutExpired/SubprocessError types caught below
from dataclasses import dataclass
from pathlib import Path

import typer

from teatree.cli.doctor.crashed_check import crashed_check
from teatree.utils.run import run_allowed_to_fail

# The representative flag: every cold-hook gate kill-switch goes through the same reader, so if
# this one cannot be read, none of them can.
_PROBE_FLAG = "snapshot_baseline_gate_enabled"

# Imports the leaf under its BARE identity with only the scripts dir on ``sys.path`` —
# exactly how the live hook reaches it — and reports what it resolves.
_PROBE = """
import json, sys
sys.path.insert(0, {scripts_dir!r})
try:
    from teatree_settings import read_cold_setting_status, teatree_bool_setting
    _, status = read_cold_setting_status({flag!r})
    print(json.dumps({{"status": status, "flag": teatree_bool_setting({flag!r})}}))
except Exception as exc:
    print(json.dumps({{"status": "probe_failed", "error": exc.__class__.__name__ + ": " + str(exc)}}))
"""

_ORM_PROBE = """
import json, sys
sys.path.insert(0, {plugin_root!r})
sys.path.insert(0, {plugin_root!r} + "/src")
try:
    from hooks.scripts.django_bootstrap import _django_setup, _probe_orm
    from teatree.hooks.orm_health import hook_venue, record_orm_health
    _django_setup()
    status, database, cause = _probe_orm()
    record_orm_health(status, database, "" if cause is None else str(cause))
    print(json.dumps({{"status": status, "interpreter": sys.executable, "database": database,
                    "venue": hook_venue(), "cause": "" if cause is None else str(cause)}}))
except Exception as exc:
    print(json.dumps({{"status": "error", "interpreter": sys.executable, "database": "unresolved",
                    "cause": type(exc).__name__ + ": " + str(exc)}}))
"""

_PROBE_TIMEOUT_SECONDS = 30

# ``HookResolution.status`` vocabulary.
_STATUS_OK = "ok"
_STATUS_PROBE_FAILED = "probe_failed"


@dataclass(frozen=True)
class HookResolution:
    """What the HOOK's interpreter reports for the cold-hook settings store.

    ``status`` is the hook-side read status (:data:`_STATUS_OK`, the leaf's own
    ``unreadable``, or :data:`_STATUS_PROBE_FAILED` when the probe itself blew up
    inside the hook interpreter). ``flag`` is :data:`_PROBE_FLAG` as the HOOK resolves it,
    and is meaningful only when ``status`` is :data:`_STATUS_OK`.
    """

    status: str
    flag: bool | None = None
    error: str = ""


def _run_hook_probe(repo_root: Path, source: str) -> dict | None:
    """Run *source* under the interpreter ``run-hook.sh`` picks; its JSON, or ``None``.

    Routes through ``run-hook.sh`` rather than :data:`sys.executable` on purpose — the
    shim's interpreter SELECTION is half the bug, so probing with the CLI's own Python
    would report a healthy read that the live hook never performs.

    ``None`` means UNASKABLE (no bash, no shim, spawn failure, empty or unparsable
    output), which every caller must degrade to a WARN rather than a FAIL.
    """
    runner = repo_root / "hooks" / "scripts" / "run-hook.sh"
    bash = shutil.which("bash")
    if bash is None or not runner.is_file():
        return None
    try:
        proc = run_allowed_to_fail(
            [bash, str(runner), "-c", source],
            # The shim exits 0 even when it finds no usable interpreter, and a crashing
            # probe still prints its JSON — so ANY exit code is informative here and the
            # stdout parse below is what decides. A raise would defeat the WARN path.
            expected_codes=None,
            timeout=_PROBE_TIMEOUT_SECONDS,
            cwd=repo_root,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    stdout = proc.stdout.strip()
    if not stdout:
        return None
    try:
        parsed = json.loads(stdout.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("status"), str):
        return None
    return parsed


def _hook_interpreter_resolution(repo_root: Path) -> HookResolution | None:
    """Ask the hook's own interpreter what it resolves for :data:`_PROBE_FLAG`; ``None`` if unaskable."""
    scripts_dir = repo_root / "hooks" / "scripts"
    parsed = _run_hook_probe(repo_root, _PROBE.format(scripts_dir=str(scripts_dir), flag=_PROBE_FLAG))
    if parsed is None:
        return None
    flag = parsed.get("flag")
    return HookResolution(
        status=parsed["status"],
        flag=flag if isinstance(flag, bool) else None,
        error=str(parsed.get("error", "")),
    )


def _check_cold_hook_settings_readable() -> bool:
    """FAIL when the hook's interpreter cannot read the settings store, or disagrees with the CLI.

    Three outcomes:

    * the hook reports the store UNREADABLE — hard FAIL. Every cold-hook gate is then
        running on its built-in default rather than the operator's configuration, and
        each ``t3 <overlay> gate <name> disable/enable`` write is inert.
    * the hook reads the store but resolves :data:`_PROBE_FLAG` differently from the CLI —
        hard FAIL naming both values. This is the CLI/hook disagreement that let a
        stored setting present as unset.
    * agreement — silently OK.

    Crash-proof: an unaskable probe (missing shim, no interpreter, timeout, unparsable
    output) is a WARN, never a hard FAIL — an undiagnosable environment must not turn
    a doctor run red on this check alone. A venue that cannot open the store ITSELF gets
    the same treatment for the COMPARISON only: the CLI side would be a shipped
    default, so a difference measures database access rather than disagreement. The two
    hook-side verdicts stand — they rest on the hook's own read, not on the CLI's.
    """
    import teatree
    from teatree.config import get_effective_settings
    from teatree.config.override_reader import config_store_readable

    repo_root = Path(teatree.__file__).resolve().parents[2]
    resolution = _hook_interpreter_resolution(repo_root)
    if resolution is None:
        typer.echo(
            "WARN  Could not ask the hook's interpreter what it resolves for the cold-hook "
            "settings store (probe did not run). Cold-hook gate flags are unverified.",
        )
        return True

    if resolution.status == _STATUS_PROBE_FAILED:
        typer.echo(
            f"WARN  Cold-hook settings probe crashed inside the hook interpreter: "
            f"{resolution.error}. Cold-hook gate flags are unverified.",
        )
        return True
    if resolution.status != _STATUS_OK:
        typer.echo(
            "FAIL  The hook's interpreter CANNOT read the teatree settings store, so every "
            "cold-hook gate is running on its built-in default instead of your configuration "
            "— each `t3 <overlay> gate <name> disable/enable` write is inert. Typically the "
            "interpreter that `hooks/scripts/run-hook.sh` selects cannot import teatree. "
            "Re-run `t3 setup`, then re-run `t3 doctor check`.",
        )
        return False

    # The CLI half of the comparison is a shipped default when THIS venue cannot
    # open the store, so a difference then measures database access rather than a
    # CLI/hook disagreement. Placed after the hook-side verdicts above, which stand on
    # the hook's own read and are unaffected by what the CLI can reach.
    if not config_store_readable():
        typer.echo(
            f"WARN  CLI-versus-hook `{_PROBE_FLAG}` agreement is UNVERIFIED: this venue cannot open the "
            "ConfigSetting store, so the CLI side of the comparison is a shipped default rather "
            "than your stored row. Re-run `t3 doctor check` from a venue that reaches the control DB.",
        )
        return True

    hook_flag = resolution.flag
    cli_flag = getattr(get_effective_settings(), _PROBE_FLAG)
    if hook_flag != cli_flag:
        typer.echo(
            f"FAIL  The CLI and the hooks disagree on `{_PROBE_FLAG}`: the CLI resolves "
            f"{cli_flag}, the hook's interpreter resolves {hook_flag}. The hooks follow their "
            f"own answer, so teatree behaves opposite to what "
            f"`t3 <overlay> config_setting get {_PROBE_FLAG}` reports. Re-run `t3 setup`, then "
            f"re-run `t3 doctor check`.",
        )
        return False
    return True


def _check_config_override_tier_healthy() -> bool:
    """FAIL when the ``ConfigSetting`` override tier degraded recently.

    The fault this surfaces is invisible by construction: a runtime read failure resolves
    every DB-home setting to a shipped default. The resolver records the degradation beside
    the control DB; without this check the record would sit there unread, and the only signal
    would be a worker log line nobody tails.

    A read that crashes is a FAIL. An ABSENT marker is healthy and
    silent, but a marker that exists and does not parse is not — it is evidence teatree
    wrote and can no longer read, and reading that as "no fault" would hide it.
    """
    from teatree.config.override_read_health import (
        MARKER_TTL_SECONDS,
        degraded_marker_unreadable,
        degraded_read_report,
        marker_path,
    )

    try:
        unreadable = degraded_marker_unreadable()
        report = None if unreadable else degraded_read_report()
    except Exception as exc:  # noqa: BLE001 — a doctor probe never raises out of a doctor run
        return crashed_check("Config-tier health marker", exc)
    if unreadable:
        typer.echo(
            f"FAIL  The config-tier health marker at {marker_path()} exists but could not be read, so "
            "whether the ConfigSetting override tier is degraded is UNKNOWN — not healthy. While it is "
            "degraded settings resolve to their declared defaults rather than "
            "your stored configuration. Inspect the file, then delete it to re-arm the record."
        )
        return False
    if report is None:
        return True
    # The caller is what makes the record actionable: the deterministic fault this tier
    # actually hit in production — a sync ORM read from inside an event loop — is settled by WHERE
    # the read was made, and the traceback at the read holds only the ORM frames.
    called_from = f" Called from: {'; '.join(report.callers)}." if report.callers else ""
    # The FIRST failure dates the fault, which is what separates a transient lock
    # from a degradation that has been resolving gates to defaults for days.
    since = dt.datetime.fromtimestamp(report.first_seen, tz=dt.UTC).isoformat(timespec="seconds")
    typer.echo(
        f"FAIL  The ConfigSetting override tier FAILED to read {report.occurrences} time(s) "
        f"(scopes: {', '.join(report.scopes)}; first seen {since}; most recent {int(report.age_seconds)}s ago). While "
        "degraded, settings resolve to their declared defaults rather "
        f"than your stored configuration.{called_from} Typical causes are a config read reached from an async "
        "frame (deterministic — fix the caller, not the DB), lock contention or an "
        "unreachable control DB, an exhausted file-handle budget, or a full disk. Fix the underlying "
        "fault; the record clears itself once no further read fails for "
        f"{MARKER_TTL_SECONDS // 3600}h, or delete {report.path or marker_path()} to acknowledge it now."
    )
    return False


def _check_hook_orm_reachable() -> bool:
    """Probe ORM access under the hook interpreter and report other recent venue failures."""
    import teatree
    from teatree.hooks.orm_health import read_orm_health

    repo_root = Path(teatree.__file__).resolve().parents[2]
    live = _run_hook_probe(repo_root, _ORM_PROBE.format(plugin_root=str(repo_root)))
    try:
        records = read_orm_health()
    except (OSError, ValueError) as exc:
        typer.echo(f"WARN  Hook ORM health records could not be read ({exc}).")
        records = []
    if live is not None:
        records = [
            live,
            *(
                r
                for r in records
                if (r.get("venue"), r.get("interpreter")) != (live.get("venue"), live.get("interpreter"))
            ),
        ]
    unreachable = [record for record in records if record.get("status") == "unreachable"]
    if unreachable:
        for record in unreachable:
            typer.echo(
                f"FAIL  Hook ORM unreachable under {record.get('interpreter', 'unknown interpreter')} "
                f"({record.get('venue', 'unknown venue')}); control DB {record.get('database', 'unknown path')}: "
                f"{record.get('cause', 'no cause recorded')}. The ORM-backed hook gates were SKIPPED."
            )
        return False
    errors = [record for record in records if record.get("status") != "ok"]
    for record in errors:
        typer.echo(
            f"FAIL  Hook ORM probe failed under {record.get('interpreter', 'unknown interpreter')} "
            f"({record.get('venue', 'unknown venue')}); control DB {record.get('database', 'unknown path')}: "
            f"{record.get('cause', 'unknown probe failure')}."
        )
    if live is None and not errors:
        typer.echo("WARN  Hook ORM reachability UNVERIFIED: the hook-interpreter ORM probe could not run.")
        return False
    return not errors
