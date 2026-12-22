"""A declared repository's project database, imported and migrated for a ticket from the ``repos`` row."""

import sys
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Unpack, override

from teatree.config.database_row import DatabaseRow
from teatree.config.declared_database import SNAPSHOT_TOOL, import_config
from teatree.config.loader import clone_root
from teatree.core.overlays.provisioning import DbImportOptions, ProvisioningHooks
from teatree.seam_default.repos import declared_repos
from teatree.types import DECLARED_DATABASE_KIND, DbImportStrategy, ProvisionStep
from teatree.utils import run
from teatree.utils.django_db import django_db_import, runner
from teatree.utils.django_db.helpers import _local_db_url
from teatree.utils.env import own_settings_environment

if TYPE_CHECKING:
    from teatree.core.models import Worktree


@dataclass(frozen=True, slots=True)
class _Declared:
    """The database a worktree's repository declares, and the reference its ticket copies."""

    database: DatabaseRow
    reference: str
    ci_dump_glob: str


def _worktree_database(worktree: "Worktree") -> _Declared | None:
    row = declared_repos().row
    repository = row.with_database(worktree.repo_path)
    if repository is None or (database := repository.database) is None or not worktree.db_name:
        return None
    reference = row.reference_of(database, worktree.ticket.variant)
    return _Declared(database, reference, repository.ci_dump_glob) if reference else None


class DeclaredDatabaseHooks(ProvisioningHooks):
    @override
    def db_import_strategy(self, worktree: "Worktree") -> DbImportStrategy | None:
        if (declared := _worktree_database(worktree)) is None:
            return None
        return {"kind": DECLARED_DATABASE_KIND, "source_database": declared.reference, "snapshot_tool": SNAPSHOT_TOOL}

    @override
    def db_import(self, worktree: "Worktree", **options: Unpack[DbImportOptions]) -> bool:
        if (declared := _worktree_database(worktree)) is None:
            return False
        from teatree.core.worktree.clone_paths import resolve_clone_path

        if (main_repo := resolve_clone_path(clone_root(), worktree)) is None:
            sys.stderr.write(f"no clone of {worktree.repo_path} under {clone_root()}: its reference migrates there\n")
            return False
        cfg = import_config(
            declared.database,
            reference=declared.reference,
            ticket_database=worktree.db_name,
            main_repo=main_repo,
            ci_dump_glob=declared.ci_dump_glob,
            dslr_snapshot=options.get("dslr_snapshot", ""),
            dump_path=options.get("dump_path", ""),
        )
        slow = options.get("slow_import", False)
        # `--force` with a slow import skips the snapshot; the importer still refuses a dump past a listed one.
        return django_db_import(
            cfg,
            skip_dslr=slow and options.get("force", False),
            slow_import=slow,
            allow_remote_dump=options.get("approve_remote_dump", False),
        )

    @override
    def post_db_steps(self, worktree: "Worktree") -> list[ProvisionStep]:
        if (declared := _worktree_database(worktree)) is None:
            return []
        checkout = Path(worktree.worktree_path)
        database = declared.database

        def on_the_ticket_database(command: tuple[str, ...]) -> None:
            target = {"DATABASE_URL": _local_db_url(worktree.db_name)}
            run.run_checked(
                [*runner.runner_prefix(checkout), *command],
                cwd=str(checkout),
                env={**own_settings_environment(), **target, **database.migrate_env},
            )

        return [
            ProvisionStep(name, partial(on_the_ticket_database, command)) for name, command in database.ticket_commands
        ]
