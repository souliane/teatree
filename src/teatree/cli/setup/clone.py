"""Teatree main-clone resolution and validation for ``t3 setup``."""

import re
from pathlib import Path

import typer

from teatree.cli.doctor import DoctorService
from teatree.path_helpers import PathHelpers
from teatree.paths import SourceTree


def find_main_clone() -> Path | None:
    """Find the teatree main clone, resolving worktrees to their main clone.

    The ``FACTORY_SRC_DIR`` env var (``/src`` in the factory image) wins over cwd
    heuristics so that ``t3 setup`` run from a worktree still targets the
    configured main clone.  When unset, fall back to
    ``DoctorService.find_teatree_repo`` (cwd → ``find_project_root``); if
    that returns a worktree, follow its ``.git`` file back to the main clone
    so the Claude plugin registration lands on a stable path.
    """
    candidate = SourceTree.configured()
    if candidate and (candidate / "pyproject.toml").is_file() and (candidate / ".git").is_dir():
        return candidate

    repo = DoctorService.find_teatree_repo()
    return _main_clone_of(repo) if repo else None


def _main_clone_of(repo: Path) -> Path | None:
    git = repo / ".git"
    if PathHelpers.is_baked_generation_root(repo) or git.is_dir():
        return repo
    if not git.is_file():
        return None
    match = re.match(r"^gitdir:\s*(.+)$", git.read_text().strip())
    if not match:
        return None
    # `.git` points to `<main-clone>/.git/worktrees/<name>`; step back up to main clone.
    main_clone_git = Path(match.group(1)).parent.parent
    return main_clone_git.parent if main_clone_git.name == ".git" and main_clone_git.is_dir() else None


def validate_repo(repo: Path | None) -> Path:
    """Validate the teatree repo is a main clone with apm.yml. Raises typer.Exit on failure."""
    if not repo:
        typer.echo("ERROR Teatree main clone not found.")
        typer.echo("      Set FACTORY_SRC_DIR to the factory's source tree.")
        raise typer.Exit(code=1)

    if not (repo / "apm.yml").is_file():
        typer.echo(f"ERROR apm.yml not found at {repo}")
        raise typer.Exit(code=1)

    return repo
