"""Canonical ticket repo identity from an overlay's declared project paths."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol, cast

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.utils.gitlab_project_path import declared_project_path


class TicketRepositoryScope(Protocol):
    @property
    def pk(self) -> int | None: ...

    @property
    def overlay(self) -> str: ...

    @property
    def repos(self) -> Iterable[str] | None: ...


def project_repo_identity_for_ticket(ticket: TicketRepositoryScope) -> "ProjectRepoIdentity":
    paths = cast("Mapping[str, str]", get_resolver("repo_project_paths")(ticket))
    return ProjectRepoIdentity(paths, listed=tuple(str(repo) for repo in ticket.repos or ()))


def branch_for_repository(extra: Mapping[str, object], repo: str) -> str:
    """The branch provisioning checks out for a named repository."""
    branches = extra.get("branches")
    value = branches.get(repo, extra.get("branch")) if isinstance(branches, dict) else extra.get("branch")
    return value if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class ProjectRepoIdentity:
    project_paths: Mapping[str, str]
    #: The ticket's repos: each keeps its own spelling, and a bare name it does not list is spelled as one of them.
    listed: tuple[str, ...] = ()

    def canonical(self, repo: str) -> str:
        """*repo* as compared: its declared path, else as listed, else the one listed full path ending in that name."""
        spelled = self.declared(repo)
        listed = {self.declared(name) for name in self.listed}
        if "/" in spelled or not spelled or spelled in listed:
            return spelled
        full = {path for path in listed if path.endswith(f"/{spelled}")}
        return full.pop() if len(full) == 1 else spelled

    def declared(self, repo: str) -> str:
        """*repo* as its own name declares it: the declared project's path, else as written, never inferred."""
        cleaned = str(repo).strip()
        return self.declared_project(cleaned) or cleaned

    def declared_project(self, repo: str) -> str:
        """Resolve a declared name or project path to its registered project, with no basename inference."""
        key = repo.strip().casefold()
        if not key or key.startswith("/"):
            return ""
        project = declared_project_path(key)
        matches = {
            declared_project_path(path): path
            for name, path in self.project_paths.items()
            if name.casefold() == key or (project and declared_project_path(path) == project)
        }
        return next(iter(matches.values())) if len(matches) == 1 and "" not in matches else ""

    def declared_names(self, project: str) -> tuple[str, ...]:
        slug = project.casefold()
        return tuple(name for name, path in self.project_paths.items() if path.casefold() == slug)

    def distinct(self, repos: Iterable[str] | None) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for repo in repos or []:
            cleaned = str(repo).strip()
            key = self.canonical(cleaned)
            if key and key not in seen:
                seen.add(key)
                result.append(cleaned)
        return result

    def heads(self, by_repo: Mapping[str, object]) -> dict[str, str]:
        """Commit SHAs by repo, each repo spelled as compared and each SHA in one case."""
        return {self.canonical(repo): str(sha).strip().lower() for repo, sha in by_repo.items()}

    def uncovered(self, required: Iterable[str] | None, covered: Iterable[str] | None) -> list[str]:
        """Each repo of *required* that *covered* does not name, spelled as compared, in first-seen order."""
        named = {self.canonical(repo) for repo in covered or [] if str(repo).strip()}
        compared = dict.fromkeys(self.canonical(repo) for repo in required or [] if str(repo).strip())
        return [repo for repo in compared if repo not in named]

    def covers(self, required: Iterable[str] | None, covered: Iterable[str] | None) -> bool:
        return not self.uncovered(required, covered)


def checkout_project(checkout: str, repos: set[str]) -> str:
    """Resolve a bare checkout only when exactly one full project path ends in that name."""
    return ProjectRepoIdentity({}, listed=tuple(repos)).canonical(checkout)
