"""The runtime self-DB migrate and default-loop seed ``t3 setup`` runs."""

import logging
import sys

import typer

from teatree.utils.django_bootstrap import SETTINGS_MODULE
from teatree.utils.env import own_settings_environment
from teatree.utils.run import run_allowed_to_fail

logger = logging.getLogger(__name__)


def _self_db_migrate_env() -> dict[str, str]:
    """Env for the runtime-interpreter self-DB migrate.

    Strips an inherited ``DJANGO_SETTINGS_MODULE`` (a worktree-specific value
    leaking from the caller would crash the subprocess with
    ``ModuleNotFoundError`` — the class) and pins ``teatree.settings``,
    so the migrate always targets the teatree-core control DB the runtime
    ``t3`` resolves.
    """
    return {**own_settings_environment(), "DJANGO_SETTINGS_MODULE": SETTINGS_MODULE}


def _self_db_migrate_cmd(*args: str) -> list[str]:
    """``python -m teatree <args>`` using the *running* interpreter.

    Running in the runtime process — not ``uv --directory <clone>`` — is the
    fix: a worktree-anchored editable install resolves its control DB by
    the *code's* on-disk location, so ``uv --directory <clone>`` auto-isolates
    onto a sibling DB the runtime never reads, while ``python -m teatree``
    (this interpreter, this installed package) resolves the exact DB the merge
    gate inspects.
    """
    return [sys.executable, "-m", "teatree", *args]


def _self_db_has_pending_migrations() -> bool:
    """Probe whether the runtime teatree self-DB has unapplied migrations.

    Runs ``python -m teatree migrate --check --no-input`` in the runtime
    interpreter: Django exits 0 when the DB is fully migrated and non-zero
    when migrations are pending. This decouples "should we migrate?" from
    "did the code change?" — a new image can carry migrations the self-DB has
    not applied yet.
    """
    result = run_allowed_to_fail(
        _self_db_migrate_cmd("migrate", "--check", "--no-input"),
        env=_self_db_migrate_env(),
        expected_codes=None,
    )
    return result.returncode != 0


def _migrate_self_db() -> None:
    """Apply pending teatree self-DB migrations non-destructively, in-process.

    A teatree git-pull can land new migrations; the self-update path must
    apply them or the sanctioned merge path breaks against the now-stale
    self-DB. Runs ``python -m teatree db migrate``, which copies the DB before
    it applies anything, in the *running* interpreter so the DB it migrates is exactly the one the runtime ``t3``
    (and the merge gate) resolves — never a ``uv --directory <clone>``
    sibling DB. Non-destructive: live ticket/session/lease state is
    preserved.

    A failure is **fail-closed**: it raises ``typer.Exit(code=1)``
    rather than swallowing a WARN, so the caller can never exit 0 with a
    half-migrated self-DB and silently break the
    fail-closed-on-unmigrated-self-DB guarantee.
    """
    typer.echo("Applying teatree self-DB migrations (non-destructive, runtime self-DB) ...")
    result = run_allowed_to_fail(
        _self_db_migrate_cmd("db", "migrate"),
        env=_self_db_migrate_env(),
        expected_codes=None,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        typer.echo("")
        typer.echo(f"!! FAIL: self-DB migration failed — {detail}")
        typer.echo("!! The teatree self-DB is left UNMIGRATED; the sanctioned merge path will fail closed.")
        typer.echo("!! Resolve the migration error and re-run `t3 setup` before relying on the merge path.")
        typer.echo("")
        raise typer.Exit(code=1)
    typer.echo("OK    self-DB migrations applied.")


def ensure_self_db_migrated(*, quiet: bool = False) -> bool:
    """Migrate the runtime teatree self-DB iff migrations are actually pending.

    Probe-gated and fully decoupled from whether a repo advanced *this
    run*: a new image can carry migrations the self-DB has not applied
    yet, and the migration must still run.  Returns ``True`` when the self-DB is left
    unmigrated (caller exits non-zero — fail-closed); ``False``
    when nothing was pending or the migration succeeded.

    With *quiet* the no-op case (nothing pending) emits nothing, so a
    caller like ``t3 setup`` stays silent on a current DB; the migrate and
    fail-closed paths always report regardless of *quiet*.

    Both probe and migrate run in the runtime interpreter (``python -m
    teatree``), so they always target the DB the runtime resolves — there
    is no clone to resolve and no ``uv`` dependency for this path.
    """
    if not _self_db_has_pending_migrations():
        if not quiet:
            typer.echo("OK    self-DB already migrated.")
        return False
    try:
        _migrate_self_db()
    except typer.Exit:
        return True
    return False


def seed_default_loops() -> None:
    """Seed the default loops + prompts into the self-DB — the install seed.

    Runs ``python -m teatree seed_loops`` in the *running* interpreter so it
    targets the exact self-DB the runtime ``t3`` resolves (the rule the
    self-DB migrate follows), with the same stripped ``DJANGO_SETTINGS_MODULE``
    env. The ``seed_loops`` command is idempotent — it ``get_or_create``s
    by name, so re-running ``t3 setup`` creates nothing new and never clobbers an
    operator-edited row.

    Best-effort, NOT fail-closed: a failure is a single WARN and the function
    returns. A missing default loop is recoverable (the operator can re-run the
    seed or add rows in the admin), so a failed seed must not abort ``t3 setup``.
    """
    result = run_allowed_to_fail(
        _self_db_migrate_cmd("seed_loops"),
        env=_self_db_migrate_env(),
        expected_codes=None,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "(no output)"
        typer.echo(f"WARN  default loop seed skipped — {detail}")
        return
    summary = result.stdout.strip().splitlines()
    if summary:
        typer.echo(f"OK    default loops: {summary[-1].strip()}")


__all__ = [
    "ensure_self_db_migrated",
    "seed_default_loops",
]
