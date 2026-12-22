"""What the importer says when it stops without a database."""

from teatree.utils.django_db.config import DjangoDbImportConfig


def slow_path(label: str) -> str:
    return (
        f"  WARNING [SLOW PATH]: {label}\n"
        "  DSLR snapshots are the expected fast path. This operation is significantly slower.\n"
    )


def snapshot_left_unused(cfg: DjangoDbImportConfig, snapshot: str) -> str:
    return (
        f"\n  REFUSED: {cfg.ref_db_name} has the DSLR snapshot {snapshot}. Restoring a dump instead replays\n"
        "  its migrations, which takes minutes to hours; the snapshot is already migrated.\n"
        f"  Restore it with: db refresh --dslr-snapshot {snapshot}\n"
        "  A dump is restored only when named with --dump-path or fetched from the remote database by an approved\n"
        "  --fresh-dump in this run; a committed or local dump is not.\n"
    )


def snapshots_unlisted(cfg: DjangoDbImportConfig, cause: Exception) -> str:
    return (
        f"\n  The DSLR snapshots of {cfg.ref_db_name} cannot be listed: {cause}\n"
        "  No dump is restored into it meanwhile, because one may exist and a dump replays its migrations.\n"
    )


def slow_paths_disabled(cfg: DjangoDbImportConfig) -> str:
    return (
        "\n  DSLR restore failed or unavailable. Non-DSLR fallbacks are disabled by default.\n"
        "  Non-DSLR paths (pg_restore, remote dump) take minutes instead of seconds.\n"
        "  To allow slow fallback paths, re-run with: --fresh-dump --user-authorized <user-id>\n"
        "  (the equivalent internal flag is `slow_import=True`)\n"
        f"  The snapshot warmer keeps {cfg.ref_db_name} current out-of-band —\n"
        "  run refresh_reference_snapshot(cfg) directly or wait for its next tick.\n"
    )


def no_source(cfg: DjangoDbImportConfig) -> str:
    remote = (
        "  To fetch a fresh dump from the remote DB, re-run with `--fresh-dump --user-authorized <user-id>`.\n"
        if cfg.remote_db_url
        else "  Configure remote_db_url in DjangoDbImportConfig to enable remote dump fetching.\n"
    )
    committed = (
        f"  - No CI dump matching {cfg.ci_dump_glob} in {cfg.main_repo_path}\n"
        if cfg.ci_dump_glob
        else "  - No committed dump: the repository declares no ci_dump_glob\n"
    )
    return (
        f"  ERROR: No database source available for '{cfg.ref_db_name}'.\n"
        f"  - No DSLR snapshot of {cfg.ref_db_name}\n"
        f"  - No dump in {cfg.dump_dir}/\n"
        f"{committed}"
        "  A reference is never built by migrating an empty database: restore a dump into it with --dump-path, and\n"
        "  its migrated state is snapshotted for every later copy.\n"
        "\n"
        f"{remote}"
    )
