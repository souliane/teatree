"""DSLR snapshot helpers for Django database provisioning.

Handles discovery, restore, and environment setup for DSLR (Django
Lightweight Snapshot Restore) snapshots used by the DB import engine in the
sibling ``importer`` module. Retention/pruning lives in ``dslr_prune``.
"""

import re
import shutil
from collections.abc import Mapping
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit

from teatree.utils import bad_artifacts, run
from teatree.utils.django_db.helpers import _local_db_url, is_env_error, split_password_from_url
from teatree.utils.env import environ, getenv
from teatree.utils.git_containment.checkout_content import refuse_checkout_content

DSLR_COMMAND_SETTING = "DSLR_CMD"
LOGIN_NOT_IN_URL = "; DSLR reads the password from its URL only, and this login's holds a character a URL cannot carry"


def find_dslr_cmd(tool_name: str) -> list[str]:
    """Return a command prefix for invoking dslr.

    Uses ``uv run`` from the **host project** (where dslr + psycopg live as
    hard dependencies), not from the target repo.

    Honour ``DSLR_CMD`` env var as an explicit override.
    """
    refuse_checkout_content(f"the {tool_name} snapshot tool")
    dslr = getenv(DSLR_COMMAND_SETTING)
    if dslr and shutil.which(dslr):
        return [dslr]
    if shutil.which("uv"):
        return ["uv", "run", tool_name]
    return []


def dslr_env(
    ref_db: str,
    *,
    url: str = "",
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    scrubbed, password = split_password_from_url(url or _local_db_url(ref_db))
    target = _as_dslr_reads_it(scrubbed, password)
    result = {**(environ() if env is None else env), "DATABASE_URL": target, "DSLR_DB_URL": target}
    if password:
        result["PGPASSWORD"] = password
    return result


def _as_dslr_reads_it(scrubbed: str, password: str) -> str:
    # DSLR gives urlsplit()'s password to the driver as it stands, even an empty one, which rules out PGPASSWORD.
    parts = urlsplit(scrubbed)
    user, _, hostport = parts.netloc.rpartition("@")
    if not password or not user:
        return scrubbed
    readable = urlunsplit(parts._replace(netloc=f"{user}:{password}@{hostport}"))
    try:
        read = urlsplit(readable)
        unchanged = (read.password, read.hostname, read.port) == (password, parts.hostname, parts.port)
    except ValueError:
        unchanged = False
    return readable if unchanged else scrubbed


def _password_in(env: Mapping[str, str]) -> str | None:
    return urlsplit(env.get("DATABASE_URL", "")).password


def take_dslr_snapshot(dslr_cmd: list[str], env: dict[str, str], snap_name: str) -> bool:
    """Snapshot the database *env*'s ``DATABASE_URL`` names as *snap_name*, replacing one of that name."""
    return (
        run.run_allowed_to_fail([*dslr_cmd, "snapshot", "-y", snap_name], env=env, expected_codes=None).returncode == 0
    )


def dslr_snap_name(ref_db: str) -> str:
    today = datetime.now(tz=UTC).strftime("%Y%m%d")
    return f"{today}_{ref_db}"


def dslr_artifact_key(snap_name: str) -> str:
    return f"dslr:{snap_name}"


class SnapshotListError(RuntimeError):
    pass


def parse_dslr_snapshots(stdout: str) -> dict[str, list[str]]:
    """Parse ``dslr list`` output, group snapshot names by tenant (suffix after date)."""
    by_tenant: dict[str, list[str]] = {}
    for line in stdout.splitlines():
        token = line.strip().split()[0] if line.strip() else ""
        if not token:
            continue
        if "_" in token:
            tenant = token.split("_", maxsplit=1)[1]
            by_tenant.setdefault(tenant, []).append(token)
    for names in by_tenant.values():
        names.sort(reverse=True)
    return by_tenant


def snapshot_inventory(
    dslr_cmd: list[str], env: Mapping[str, str] | None = None, *, required_for: str = ""
) -> dict[str, list[str]]:
    # DSLR prints a Rich table. Keep each PostgreSQL name in one unstyled cell even on a narrow terminal.
    terminal = {**(environ() if env is None else env), "COLUMNS": "160", "NO_COLOR": "1", "TERM": "dumb"}
    terminal.pop("FORCE_COLOR", None)
    result = run.run_allowed_to_fail([*dslr_cmd, "list"], env=terminal, expected_codes=None)
    if result.returncode == 0:
        return parse_dslr_snapshots(result.stdout)
    if required_for:
        said = result.stderr.strip()[-300:] or "no output"
        said += LOGIN_NOT_IN_URL if terminal.get("PGPASSWORD") and not _password_in(terminal) else ""
        msg = f"DSLR could not list snapshots for {required_for} (exit {result.returncode}): {said}"
        raise SnapshotListError(msg)
    return {}


def find_dslr_snapshots(dslr_cmd: list[str], env: dict[str, str], ref_db: str, *, required: bool = False) -> list[str]:
    """Return matching DSLR snapshots sorted newest-first, excluding bad artifacts."""
    names = snapshot_inventory(dslr_cmd, env, required_for=ref_db if required else "").get(ref_db, [])
    return [name for name in names if not bad_artifacts.is_bad(dslr_artifact_key(name))]


def restore_ref_from_dslr(dslr_cmd: list[str], env: dict[str, str], snap_name: str) -> tuple[bool, bool, str]:
    """Restore a DSLR snapshot. Returns (success, is_env_error, stderr)."""
    result = run.run_allowed_to_fail([*dslr_cmd, "restore", snap_name], env=env, expected_codes=None)
    if result.returncode == 0:
        return True, False, ""
    return False, is_env_error(result.stderr), result.stderr.strip()


def extract_failing_migration(stdout: str) -> str | None:
    match = re.search(r"Applying (\w+\.\w+)\.\.\.", stdout)
    return match.group(1) if match else None
