"""The importer's configuration for a repository's declared database: one reading for `db refresh` and a run's stack.

The flow is :class:`~teatree.utils.django_db.DjangoDbImporter`'s, described in
``skills/workspace/references/database-import.md``.
"""

from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from teatree.config.database_row import DatabaseRow
from teatree.utils.django_db.config import DjangoDbImportConfig

SNAPSHOT_TOOL = "dslr"
LOCAL_DUMP_FOLDER = ".data"


def import_config(
    database: DatabaseRow,
    *,
    reference: str,
    ticket_database: str,
    main_repo: Path,
    environment: Mapping[str, str] = MappingProxyType({}),
    **source: str,
) -> DjangoDbImportConfig:
    """*environment* is what the caller's own migrate needs; the row's ``migrate_env`` is laid over it.

    *source* names what a restore reads: the committed dump, a snapshot or a dump file.
    """
    return DjangoDbImportConfig(
        ref_db_name=reference,
        ticket_db_name=ticket_database,
        main_repo_path=str(main_repo),
        dump_dir=str(main_repo / LOCAL_DUMP_FOLDER),
        dump_glob=f"*{reference}*.pgsql",
        snapshot_tool=SNAPSHOT_TOOL,
        migrate_env_extra={**environment, **database.migrate_env},
        **source,
    )
