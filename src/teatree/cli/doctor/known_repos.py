"""The git checkouts the repo-scoped doctor checks walk: teatree core, then each registered overlay repo."""

from pathlib import Path

from teatree.config import discover_overlays
from teatree.utils import git


def git_toplevel(path: Path) -> Path | None:
    if not path.is_dir():
        return None
    top = git.run(repo=str(path), args=["rev-parse", "--show-toplevel"])
    return Path(top).resolve() if top else None


def collect_repos() -> list[tuple[str, Path]]:
    from teatree.cli.setup.clone import find_main_clone

    repos: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    if (core := find_main_clone()) is not None:
        resolved = core.resolve()
        repos.append(("teatree", resolved))
        seen.add(resolved)
    for entry in discover_overlays():
        if entry.project_path is None:
            continue
        repo = git_toplevel(entry.project_path.expanduser())
        if repo is None or repo in seen:
            continue
        seen.add(repo)
        repos.append((entry.name, repo))
    return repos
