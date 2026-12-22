# Models, migrations and management commands

## Models and migrations

Models, their FSMs and fields: [BLUEPRINT.md](../BLUEPRINT.md) and [the lifecycle page](lifecycle-fsm.md).

### New model queried on the always-run path (Non-Negotiable)

A new model read on every loop tick or at import/startup (scanners in `build_default_jobs`, signal handlers, statusline builders) must tolerate a missing table: materialise the queryset inside `except (OperationalError, ProgrammingError):
return <empty>`, narrow so a real DB outage still surfaces via `_run_job` (exemplar: `IncomingEventsScanner.scan`).

### New model: the admin registers it (Non-Negotiable)

`core/admin.py` ends by registering every core model without a hand-written admin with `ReadOnlyAdmin`; customise one with a subclass above that call, or from an instance package with `admin.site.unregister(Model)` then `register`. A writable admin
needs its label and reason in `WRITABLE_ADMINS` in `tests/conformance/test_every_model_has_an_admin.py`; a model outside `core` or with a composite primary key (`UNREGISTRABLE` there) fails that test until handled.

### The control database is PostgreSQL

`FACTORY_CONTROL_DB_URL`, or the mounted secret `factory-control-db-url`, names it; `teatree.config.control_database` is
the one home of that URL and of `DATABASES`. No repo file carries a connection detail, and an agent run is never given
the URL. Tests run on the server `FACTORY_TEST_DB_URL` names ([docs/contributing.md](../contributing.md)).

### Squashing the migrations (Non-Negotiable)

Core and ops each start from one migration, `0001_postgres_start`. Whoever squashes an app's migrations again follows
both rules, in the code and in the squash PR's deploy note:

- **The squashed initial migration takes a NEW name**, never `0001_initial` and never a name any install already recorded, and it
  replaces nothing: older code meeting the squashed database then stops at its first `CreateModel`, where a reused name would replay
  destructive migrations over it. Every retired name joins `_PRE_SQUASH_ROWS` in `tests/teatree_core/test_migration_squash_existing_db.py`.
- **The squash has no automatic rollback.** `migrate` cannot undo the rewrite of the app's rows in `django_migrations`; the only
  rollback is the pre-squash backup taken in the maintenance window, named in the note.

## Deciding Where a New Command Lives (Non-Negotiable)

Anything that touches the Django ORM is a **management command** in `core/management/commands/` (django-typer `TyperCommand`, heavy imports inline in `handle()`), never a Typer command with a manual `django.setup()`. The CLI in
`cli/<group>.py` stays thin (`django.setup()` + `call_command(...)`) and imports nothing from `core/` or `backends/` at module level. Tests use `call_command()`. Management commands propagate failures with `raise SystemExit(N)`. Use the [`RefusalExitTyperCommand` contract](https://github.com/souliane/teatree/blob/main/skills/internals/SKILL.md#structured-refusals-return-the-dict-inherit-the-non-zero-exit) when in-process callers need a structured refusal. The overlay bridge preserves numeric child exit codes and reports signal terminations as `128 + signal`.
Instance commands (`t3 teatree …`) delegate through `managepy()`; commands that never touch Django stay plain Typer commands.
