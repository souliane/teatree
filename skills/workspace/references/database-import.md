# Project Database Import

> Load when a worktree needs its project database: `db refresh`, `db restore-ci`, `worktree provision`, or a
> question about where a ticket's database comes from.

One flow builds every project database: `DjangoDbImporter` (`src/teatree/utils/django_db/importer.py`). An instance
declares its values per repository in the `repos` settings row; `src/teatree/config/declared_database.py` turns them
into the importer's configuration, for `db refresh` (`src/teatree/seam_default/database_facet.py`) and for a run's
own stack alike. Nothing else restores a dump or copies a reference.

## The Flow

Every source restores into the **reference database**, never into a ticket's own. The reference is migrated (and
snapshotted when migrations were applied), then the ticket database is created from it as a PostgreSQL template copy
(`createdb -T`), which takes seconds. The ticket database then gets only the migrations its branch adds.

**Source order** (`DjangoDbImporter.run`):

1. **Explicit dump** passed with `--dump-path`, and nothing else when it fails.
2. **DSLR snapshot** of the reference, or a first snapshot taken from a reference that is already populated. This is
   the fast path, and the only one a default import tries.
3. **Newest local dump** `<main clone>/.data/*<reference>*.pgsql`, only when the slow paths are enabled.
4. **Remote `pg_dump`**, only with `--fresh-dump` plus an explicit approval for that run: a person typing `yes` at a
   terminal, or a recorded `db approve` presented again with `--user-authorized <id>`. An agent never approves its
   own fresh dump.
5. **Committed dump** matching the repository's `ci_dump_glob` in the main clone, only when the slow paths are enabled.

With none of them the import stops and names what is missing. A reference is never built by migrating an empty
database: that runs every migration from the first one, which a snapshot or a dump exists to avoid.

```mermaid
flowchart TD
    A[db import] --> B{--dump-path given?}
    B -- Yes --> R[Restore that dump into the reference]
    B -- No --> L{DSLR snapshots listed?}
    L -- Yes --> C{Snapshot skipped?}
    C -- No --> S[Restore snapshot into the reference]
    S -- Failed --> D
    C -- Yes --> D{Slow paths enabled?}
    L -- None listed --> D
    L -- List failed --> D
    D -- No --> X[Stop: no source]
    D -- Yes --> G{A snapshot listed, or the list failed?}
    G -- Yes --> F1{Approved --fresh-dump fetched one now?}
    F1 -- Yes --> R
    F1 -- No --> Z[Refused: names the snapshot or the list error]
    G -- No --> E{Local dump?}
    E -- Yes --> R
    E -- No --> F{--fresh-dump and approved?}
    F -- Yes --> P[pg_dump into .data] --> R
    F -- No --> H{Committed dump?}
    H -- Yes --> R
    H -- No --> X
    R --> M[Migrate the reference, snapshot if migrations applied]
    S --> M
    M --> T[createdb ticket database -T reference]
    T --> U[Post-DB steps: migrate the ticket database with its checkout, then the declared steps]
```

## A Dump Is Never Restored Past a Snapshot

Restoring a dump replays every migration the dump predates, which takes minutes to hours on a large project. When the
reference has a DSLR snapshot, no slow path restores a dump into it: not `db restore-ci`, not a `--fresh-dump`, not a
provision with the slow import, and not after the snapshot's own restore failed. The refusal names the snapshot and
the command that restores it:

```bash
t3 <overlay> db refresh --dslr-snapshot <name>
```

Two requests still reach a dump while a snapshot exists: `--dump-path <file>`, and the dump an approved
`--fresh-dump` fetched from the remote database in that run. A committed or local dump is never restored past a
snapshot, and a snapshot list that fails counts as a snapshot: it refuses those dumps rather than reading as none. A
reference with no snapshot is restored from its dump as before. The snapshot warmer brings only a listed snapshot
current; with none it migrates nothing.

Never restore a dump and run `manage.py migrate` by hand to get a project database: it repeats the slow path this
flow exists to avoid, and its result is not the reference the next ticket copies.

## Commands

| Command | Sources tried |
|---------|---------------|
| `t3 <overlay> db refresh` | explicit dump or DSLR snapshot only (the fast path) |
| `t3 <overlay> db refresh --dslr-snapshot <name>` | that snapshot |
| `t3 <overlay> db refresh --dump-path <file>` | that dump file |
| `t3 <overlay> db refresh --force` | the same as `db refresh`: the ticket database is always dropped and copied again |
| `t3 <overlay> db refresh --fresh-dump` | after approval: the DSLR snapshot; with none listed, local dump, remote `pg_dump`, committed dump; past a listed snapshot (`--force` skips it, or its restore failed) only the dump it fetches. Refused before any approval for a declared repository, which has no remote database |
| `t3 <overlay> db restore-ci` | refused while a snapshot exists or the list fails; otherwise local dump, committed dump |
| `t3 <overlay> db migrate-app` | no import: applies the checkout's pending migrations to the ticket database |
| `t3 <overlay> worktree provision` | the same import as `db refresh`, skipped when the ticket database exists |

`db refresh` runs the post-DB steps after the import; `db restore-ci` does not. The post-DB steps are the ticket
migrate (`django-migrate`, always first) and then each declared step, such as one that ensures feature flags; every
step gets the ticket database's address and the declared `migrate_env`. Every `manage.py` of the checkout, the
reference migrate included, starts without the factory's own `DJANGO_SETTINGS_MODULE`
(`teatree.utils.env.own_settings_environment`), so the checkout picks its own.

DSLR snapshots are named `YYYYMMDD_<reference>` and shared by every ticket that copies that reference. They live on
the PostgreSQL server itself, as databases DSLR manages, so they are visible only to a process that logs in to that
server.

## Declaring a Repository's Database

A repository entry of the `repos` row carries a `database` table (`src/teatree/config/database_row.py`):

| Key | Meaning |
|-----|---------|
| `reference` | the reference database's name; `{variant}` stands for the ticket's variant, after `variant_aliases` |
| `migrate_env` | environment the repository's `manage.py migrate` and its steps need |
| `steps` | named commands for the checkout's Python (`["manage.py", ...]`), run in order on the ticket database after its migrate |

The committed dump is the repository's own `ci_dump_glob`, beside the table; leave it out when it commits none.

Derived, not declared: local dumps are `<main clone>/.data/*<reference>*.pgsql`, the snapshot tool is DSLR, and the
ticket database is the worktree's `db_name`. A repository with no `database` table has no project database and the
commands above say so. A `reference` with `{variant}` gives no database to a ticket without a variant, and a brand
variant names its tenant's reference through `variant_aliases`. `migrate_env` never carries `DATABASE_URL`, and a step name is lowercase words joined by hyphens.

The remote dump's address is not declared in the row: a database address with its login does not belong in settings.
So a declared repository has no remote dump, step 4 is skipped for it, and `--fresh-dump` is refused for it. A
repository is matched by its declared name or its project path in any spelling, never by the last path component.

## Where the Import Runs

The import runs where a role may run a checkout's code. Where run pods hold the project database
(`src/teatree/utils/run_database.py`), a role refuses these commands and `t3 <overlay> run tests` builds the test
databases in the pod from the committed dump and the newer migrations, cached as a DSLR snapshot per fingerprint of the
migration files (`src/teatree/ticket_database/slot_test_db.py`). A declared database does not stop the quality jobs
(`push-gate`, `verify-gates`, `review-evidence`, mutation, revert sweep) from going to a run pod: they never read the
tenants' data (`src/teatree/core/quality_job_route.py`).
