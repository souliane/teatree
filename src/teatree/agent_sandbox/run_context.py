"""A run's ticket and checkouts as a JSON snapshot, so a slot with no database still resolves its own worktree."""

import json
import os
import re
import shutil
import tempfile
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from django.core import serializers

from teatree.config.loader import load_config
from teatree.config.repos_row import DeclaredReposError
from teatree.config.run_snapshot import E2E_REPOS_KEY, RUN_CONTEXT_SETTING
from teatree.core.models import Ticket, Worktree
from teatree.merge_gates.mandatory_e2e_ticket_repos import project_path_of
from teatree.seam_default.e2e_repo import declared_e2e_config
from teatree.seam_default.repos import declared_repos
from teatree.ticket_database.slot_test_db import DUMP_GLOB_KEY
from teatree.ticket_database.suite_server import TEST_DATABASE_ENV_KEY

#: The key of a worktree's ``extra`` in a run's snapshot holding the browser suite the instance declares.
E2E_CONFIG_KEY = "e2e_config"
SNAPSHOT_NAME = "run_context.json"
SNAPSHOT_MODE = 0o444
SECRET_NAME = re.compile(r"token|secret|password|credential|api[_-]?key", re.IGNORECASE)


class RunContextError(RuntimeError):
    pass


def _without_secrets(value: object) -> object:
    if isinstance(value, Mapping):
        return {name: _without_secrets(item) for name, item in value.items() if not SECRET_NAME.search(str(name))}
    if isinstance(value, list):
        return [_without_secrets(item) for item in value]
    return value


def _declared_test_database(repo_path: str) -> dict[str, str]:
    """What the worktree's repository declares about its test database; nothing while the row is unreadable."""
    try:
        repos, project = declared_repos(), project_path_of(repo_path)
        declared = {
            DUMP_GLOB_KEY: repos.ci_dump_globs.get(project, ""),
            TEST_DATABASE_ENV_KEY: repos.test_database_envs.get(project, ""),
        }
    except DeclaredReposError:
        return {}
    return {key: value for key, value in declared.items() if value}


def write_run_context(directory: Path, ticket: Ticket) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    browser_suite = {E2E_CONFIG_KEY: suite} if (suite := declared_e2e_config()) else {}
    for unnamed in ticket.worktrees.filter(db_name=""):  # rows saved before the model named its database
        unnamed.save(update_fields=["db_name"])
    objects = json.loads(serializers.serialize("json", [ticket, *ticket.worktrees.all()]))
    if suites := load_config().raw.get("e2e_repos"):
        objects[0]["fields"]["extra"] = {**(objects[0]["fields"]["extra"] or {}), E2E_REPOS_KEY: suites}
    for entry in objects:
        entry["fields"] = _without_secrets(entry["fields"])
        if entry["model"].endswith(".worktree"):
            entry["fields"]["extra"].update(_declared_test_database(entry["fields"]["repo_path"]) | browser_suite)
    run_directory = Path(tempfile.mkdtemp(dir=directory, prefix=f"ticket-{ticket.pk}-"))
    snapshot = run_directory / SNAPSHOT_NAME
    snapshot.write_text(json.dumps(objects), encoding="utf-8")
    snapshot.chmod(SNAPSHOT_MODE)
    run_directory.chmod(0o555)
    return snapshot


def discard(snapshot: Path) -> None:
    snapshot.parent.chmod(0o700)
    shutil.rmtree(snapshot.parent, ignore_errors=True)


@contextmanager
def run_context_file(directory: Path, ticket: Ticket) -> Generator[Path]:
    snapshot = write_run_context(directory, ticket)
    try:
        yield snapshot
    finally:
        discard(snapshot)


@dataclass(frozen=True, slots=True)
class RunContext:
    worktrees: list[Worktree]

    def worktree_for(self, cwd: str) -> Worktree | None:
        here = Path(cwd).resolve()
        inside = [
            wt for wt in self.worktrees if wt.worktree_path and here.is_relative_to(Path(wt.worktree_path).resolve())
        ]
        return max(inside, key=lambda wt: len(Path(wt.worktree_path).resolve().parts)) if inside else None


def load(path: Path) -> RunContext:
    try:
        objects = [entry.object for entry in serializers.deserialize("json", path.read_text(encoding="utf-8"))]
    except (OSError, ValueError, KeyError, TypeError, serializers.base.DeserializationError) as exc:
        msg = f"the run context {path} cannot be read: {exc}"
        raise RunContextError(msg) from exc
    tickets = [item for item in objects if isinstance(item, Ticket)]
    worktrees = [item for item in objects if isinstance(item, Worktree)]
    for worktree in worktrees:
        worktree.ticket = next(ticket for ticket in tickets if ticket.pk == worktree.ticket_id)
    return RunContext(worktrees)


def active() -> RunContext | None:
    named = os.environ.get(RUN_CONTEXT_SETTING)
    return load(Path(named)) if named else None


def e2e_config_in_run() -> dict[str, str] | None:
    """The declared browser suite the run was given, empty when none is declared; ``None`` outside a run."""
    context = active()
    if context is None:
        return None
    return next((wt.extra[E2E_CONFIG_KEY] for wt in context.worktrees if wt.extra.get(E2E_CONFIG_KEY)), {})


def worktree_in_run(cwd: str) -> Worktree | None:
    context = active()
    return context.worktree_for(cwd) if context is not None else None
