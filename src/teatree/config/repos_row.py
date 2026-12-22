"""The repositories an instance declares: one ``repos`` settings row, read and checked here and nowhere else.

Standard library only, so the privileged git, which runs without site packages, reads the same row through
:func:`pin`. Readers take the typed table from the seam default's ``declared_repos``.
"""

import json
import re
import sys
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import NamedTuple, Self
from urllib.parse import urlsplit

from teatree.config.database_row import DatabaseRow, database
from teatree.config.repo_entry_fields import (
    DeclaredReposError,
    checkout_glob,
    choice,
    flag,
    issue_numbers,
    rule_tables,
    string_map,
    text,
    texts,
    url_variable,
)
from teatree.deploy_roles import deployed_role
from teatree.utils.forge import FORGE_HOSTS, FORGES
from teatree.utils.forge_repository import canonical_forge_repository
from teatree.utils.git_remote import local_remote, remote_coordinates
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.url_slug import project_slug_from_ref

REPOS_SETTING = "repos"
UNRESOLVED_PUSH_DESTINATION = "the push destination could not be established on a supported forge"
OWNERS = frozenset({"engineering", "devops"})
#: The review value of a repository the factory reviews itself, so no review request is posted for it.
REVIEWED_BY_THE_FACTORY = "factory"
#: How long one read of the row serves later calls; a change through ``config_setting set`` shows within it.
READ_SECONDS = 30.0

_REPO_KEYS = frozenset(
    {
        "project_path",
        "forge",
        "product_workflow",
        "default_branch",
        "owner",
        "review",
        "enforces_mr_metadata",
        "ci_test_jobs",
        "actions",
        "protected_ci_files",
        "owner_merge",
        "merge_train",
        "mandatory_e2e",
        "merge_rules",
        "closed",
        "closed_exempt_issues",
        "ci_dump_glob",
        "test_database_env",
        "database",
    }
)
_ROW_KEYS = frozenset({"repositories", "trackers", "review_channels", "variant_aliases", "instance"})
INSTANCE_KEYS = frozenset({"factory_repo", "engineering_review_channel", "branch_prefix"})
#: One ref-safe path component and its slash: the namespace the factory names its ticket branches in.
_BRANCH_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/")


class RepoAction(StrEnum):
    READ = "read"
    REVIEW = "review"
    COMMENT = "comment"
    PUSH_BRANCH = "push_branch"
    OPEN_MR = "open_mr"
    MERGE = "merge"
    APPROVE = "approve"
    CHANGE_CI = "change_ci"
    WRITE_ISSUE = "write_issue"
    WRITE_REPOSITORY = "write_repository"
    WRITE_AS_BOT = "write_as_bot"
    MERGE_UNATTENDED = "merge_unattended"
    SWEEP_ISSUES = "sweep_issues"
    REVIEW_UNASKED = "review_unasked"

    def refusal(self, project: str, *, forge: str, row: "DeclaredRow | None" = None) -> str:
        try:
            row = declared_row() if row is None else row
        except DeclaredReposError as exc:
            return self._refused_on(project, forge, str(exc))
        return self._decided(project, forge, row)

    def write_refusal(self, project: str, *, forge: str) -> str:
        """The refusal a write is decided on: the row read live, as :meth:`DeclaredRow.for_writes` reads it."""
        try:
            row = DeclaredRow.for_writes()
        except DeclaredReposError as exc:
            return self._refused_on(project, forge, str(exc))
        return self._decided(project, forge, row)

    def _refused_on(self, project: str, forge: str, why: str) -> str:
        path = canonical_forge_repository(project.strip()) or project
        return f"{self} is refused on {f'{path} ({forge})' if path else 'the target repository'}: {why}"

    def _decided(self, project: str, forge: str, row: "DeclaredRow") -> str:
        if allows(project, self, forge=forge, row=row):
            return ""
        if not row.readable:
            return self._refused_on(project, forge, "the repos row could not be read from the control database")
        return self._refused_on(project, forge, f"add or update its repos.repositories row with the {self} action")


class DeclaredReposUnreadableError(DeclaredReposError):
    """The store that holds the ``repos`` row is configured but could not be read, so nothing reads as declared."""


class RemoteRepository(NamedTuple):
    forge: str
    project: str

    @classmethod
    def from_url(cls, url: str) -> Self | None:
        scheme, separator, _destination = url.strip().partition("://")
        if separator and scheme.casefold() not in {"https", "http", "ssh", "git", "git+ssh", "ssh+git"}:
            return None
        located = remote_coordinates(url.strip())
        if located is None:
            return None
        host, path = located
        name = host.rstrip(".").casefold()
        forge = next((kind for kind, base in FORGE_HOSTS.items() if name == base or name.endswith(f".{base}")), "")
        if not forge and "gitlab" in name.split(".") and not name.startswith("gitlab.com."):
            forge = "gitlab"
        project = canonical_project_path(path)
        if forge == "github" and project.count("/") != 1:
            return None
        return cls(forge, project) if forge and project else None

    @classmethod
    def push_refusal(cls, url: str) -> str:
        target = cls.from_url(url)
        if target is None:
            return "" if local_remote(url) else UNRESOLVED_PUSH_DESTINATION
        return target.refusal(RepoAction.PUSH_BRANCH) or target.refusal(RepoAction.READ)

    def refusal(self, action: RepoAction) -> str:
        return action.write_refusal(self.project, forge=self.forge)

    def uses_product_workflow(self) -> bool:
        return declared_row().uses_product_workflow(self.project, self.forge)

    @classmethod
    def named_by(cls, target: str, forge: str = "") -> tuple[Self, ...]:
        """The repositories *target* may name, read here alone for every write and post.

        A clone or web address, with or without its scheme, names one on its host's forge; a project path names one on
        *forge*, else one on every forge; anything else names none.
        """
        text = target.strip()
        if located := cls.from_item_url(text) or cls.from_url(text) or cls.from_url(f"https://{text}"):
            return (located,)
        project = canonical_project_path(text)
        return tuple(cls(kind, project) for kind in ((forge,) if forge else sorted(FORGES))) if project else ()

    @classmethod
    def from_item_url(cls, url: str) -> Self | None:
        try:
            location = urlsplit(url)
            project = project_slug_from_ref(url)
        except ValueError:
            return None
        if not (location.scheme and location.netloc and project):
            return None
        return cls.from_url(f"{location.scheme}://{location.netloc}/{project}")


@dataclass(frozen=True, slots=True)
class RepoRow:
    """One declared repository and everything the instance knows about it."""

    name: str
    project_path: str
    default_branch: str
    review_team: str
    review: str
    enforces_mr_metadata: bool
    repo_actions: frozenset[RepoAction] = field(repr=False)
    forge: str = "gitlab"
    product_workflow: bool = False
    ci_test_jobs: tuple[str, ...] = ()
    protected_ci_files: frozenset[str] = frozenset()
    owner_merge: bool = False
    merge_train: bool = False
    mandatory_e2e: bool = False
    merge_rules: tuple[Mapping[str, object], ...] | None = field(default=None, hash=False)
    closed: bool = False
    closed_exempt_issues: tuple[int, ...] = ()
    #: The committed, migrated test database a run restores first, as a glob under the checkout; empty for none.
    ci_dump_glob: str = ""
    #: The variable a suite that makes its own test databases reads its server from; empty restores them before a run.
    test_database_env: str = ""
    database: DatabaseRow | None = None

    @property
    def canonical_path(self) -> str:
        return canonical_forge_repository(self.project_path)


class RepositoryReaders(NamedTuple):
    project: str
    colleagues: bool


@dataclass(frozen=True, slots=True)
class TrackerRow:
    name: str
    project_path: str
    routes: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class DeclaredRow:
    """The parsed row; ``readable`` is false when a configured store could not be read at all."""

    repositories: tuple[RepoRow, ...] = ()
    trackers: tuple[TrackerRow, ...] = ()
    factory_repo: str = ""
    review_channels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    engineering_review_channel: str = ""
    variant_aliases: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    #: The namespace of the factory's ticket branches; empty leaves it to the deployment mode.
    branch_prefix: str = ""
    readable: bool = True

    @classmethod
    def for_writes(cls) -> "DeclaredRow":
        """The row a forge write is decided on: read live, and from the control database wherever one is deployed."""
        return readable_declared_row(require_store=deployed_role(), live=True)

    def forges_of(self, project: str) -> frozenset[str]:
        path = canonical_forge_repository(project)
        return frozenset(repo.forge for repo in self.repositories if repo.canonical_path == path)

    @classmethod
    def colleagues_read(cls, project: str, forge: str = "gitlab") -> bool:
        """Whether colleagues read *project*: on the product workflow, and every project while the row is unread."""
        colleagues = declared_row().colleague_repository_when_read(project, forge)
        return bool(project) if colleagues is None else colleagues

    @classmethod
    def readers_of(cls, target: str, forge: str = "") -> RepositoryReaders:
        """The repository *target* names and whether colleagues may read it.

        Only a declared repository off the product workflow is the owner's alone: an undeclared, unread or unreadable
        target is theirs.
        """
        row = declared_row()
        named = RemoteRepository.named_by(target, forge)
        declared = [found for repo in named if (found := row.repository(repo.project, repo.forge)) is not None]
        own = row.readable and bool(declared) and not any(repo.product_workflow for repo in declared)
        return RepositoryReaders(named[0].project if named else "", colleagues=not own)

    @property
    def factory_repo_row(self) -> RepoRow | None:
        return next((repo for repo in self.repositories if repo.name == self.factory_repo), None)

    def repository(self, project: str, forge: str) -> RepoRow | None:
        path = canonical_forge_repository(project.strip())
        return next((repo for repo in self.repositories if repo.forge == forge and repo.canonical_path == path), None)

    def readable_repository(self, project: str, forge: str) -> RepoRow | None:
        """*project*'s row when it is declared with ``read``, which is what a run or a colleague may read."""
        return self.repository(project, forge) if allows(project, RepoAction.READ, forge=forge, row=self) else None

    def protected_ci_files_of(self, project: str, forge: str) -> frozenset[str]:
        repository = self.repository(project, forge)
        return repository.protected_ci_files if repository is not None else frozenset()

    def restricts_reads(self, forge: str) -> bool:
        return any(
            repo.forge == forge and not allows(repo.canonical_path, RepoAction.READ, forge=forge, row=self)
            for repo in self.repositories
        )

    def uses_product_workflow(self, project: str, forge: str) -> bool:
        repository = self.repository(project, forge)
        return bool(project) and (not self.readable or (repository is not None and repository.product_workflow))

    def with_database(self, repository: str) -> RepoRow | None:
        """The entry of *repository*, by its declared name or its project path in any spelling, declaring a database."""
        project = canonical_forge_repository(repository)
        return next(
            (
                repo
                for repo in self.repositories
                if repo.database is not None
                and (repository == repo.name or (project and project == repo.canonical_path))
            ),
            None,
        )

    def tenant_of(self, variant: str) -> str:
        """The tenant whose data *variant* is read as: the one ``variant_aliases`` names, else itself."""
        return self.variant_aliases.get(variant, variant)

    def reference_of(self, database: DatabaseRow, variant: str) -> str:
        """The reference *variant*'s tickets copy, a brand read as its tenant; ``""`` for a per-variant one unnamed."""
        tenant = self.tenant_of(variant)
        return "" if database.per_variant and not tenant else database.reference_for(tenant)

    @property
    def protected_ci_by_project(self) -> Mapping[str, frozenset[str]]:
        return MappingProxyType(
            {
                repo.canonical_path: repo.protected_ci_files
                for repo in self.repositories
                if repo.forge == "gitlab"
                and allows(repo.canonical_path, RepoAction.PUSH_BRANCH, forge=repo.forge, row=self)
                and not allows(repo.canonical_path, RepoAction.CHANGE_CI, forge=repo.forge, row=self)
            }
        )

    def colleague_repository_when_read(self, project: str, forge: str = "gitlab") -> bool | None:
        """Whether *project* uses the product workflow; ``None`` when the row or the project cannot be read."""
        readable = self.readable and canonical_project_path(project)
        return self.uses_product_workflow(project, forge) if readable else None

    def governs_mr_metadata(self, slug: str) -> bool:
        """Whether the declared title and description rules grade *slug*'s merge requests.

        Only a repository declared as checking them in its own CI is graded, matched on the full path. A blank
        (unresolved) target and an unread row keep the full policy, so the scoping never fails open.
        """
        governed = {repo.canonical_path for repo in self.repositories if repo.enforces_mr_metadata}
        return not slug.strip() or not self.readable or canonical_project_path(slug) in governed

    def declares_tracker(self, path: str) -> bool:
        """Whether *path* is the project of a declared issue tracker; a path that is no project path is none."""
        wanted = canonical_project_path(path.strip())
        return bool(wanted) and any(canonical_project_path(tracker.project_path) == wanted for tracker in self.trackers)

    @property
    def closed_projects(self) -> Mapping[str, tuple[int, ...]]:
        """The projects closed to the factory's writes, by canonical path, each with the issues still open to it."""
        return MappingProxyType(
            {repo.canonical_path: repo.closed_exempt_issues for repo in self.repositories if repo.closed}
        )


@dataclass(frozen=True, slots=True)
class RowRead:
    value: object | None
    readable: bool
    #: Why an unreadable read failed, for the reader that reports it; empty when it was read.
    reason: str = ""


@dataclass(slots=True)
class _ReadState:
    pinned: RowRead | None = None
    cached: tuple[float, RowRead] | None = None
    parsed: tuple[RowRead, DeclaredRow] | None = None


_STATE = _ReadState()


def pin(read: RowRead | None) -> None:
    """Serve *read* to every later call of this process, or stop serving one with ``None``."""
    _STATE.pinned, _STATE.cached, _STATE.parsed = read, None, None


def read_row(*, require_store: bool = False, live: bool = False) -> RowRead:
    """The stored row, read live for write decisions."""
    if _STATE.pinned is not None:
        return _STATE.pinned
    use_cache = not (live or require_store)
    now = time.monotonic()
    if use_cache and _STATE.cached is not None and now - _STATE.cached[0] < READ_SECONDS:
        return _STATE.cached[1]
    from teatree.config import cold_reader  # the store driver is absent where the privileged git runs

    url = cold_reader.control_db_url() if require_store else None
    if require_store and not url:
        return RowRead(None, readable=False)
    stored = cold_reader.read_setting_confirmed(REPOS_SETTING, db_url=url)
    read = RowRead(stored.value, stored.readable)
    # A failed read is asked again next call: kept, it would close every project for the whole window.
    if use_cache:
        _STATE.cached = (now, read) if read.readable else None
    return read


#: The exit status of :func:`main` when the store is configured but could not be read.
UNREADABLE_EXIT = 3


def main() -> int:
    """Print the stored row as JSON (``null`` when none), for a caller that has no store driver of its own."""
    read = read_row()
    if not read.readable:
        return UNREADABLE_EXIT
    sys.stdout.write(json.dumps(read.value) + "\n")
    return 0


def declared_row(*, require_store: bool = False, live: bool = False) -> DeclaredRow:
    read = read_row(require_store=require_store, live=live)
    if not read.readable:
        return DeclaredRow(readable=False)
    cached = _STATE.parsed
    if cached is not None and cached[0] is read:
        return cached[1]
    declared = parse_row(read.value)
    _STATE.parsed = (read, declared)
    return declared


def governs_mr_metadata(slug: str) -> bool:
    return declared_row().governs_mr_metadata(slug)


def declares_tracker(path: str) -> bool:
    return declared_row().declares_tracker(path)


_OPEN_ONLY = frozenset({RepoAction.REVIEW_UNASKED, RepoAction.SWEEP_ISSUES})


def allows(project: str, action: RepoAction, *, forge: str, row: DeclaredRow | None = None) -> bool:
    declared = declared_row() if row is None else row
    if not declared.readable or forge not in FORGES or not canonical_forge_repository(project.strip()):
        return False
    if (repository := declared.repository(project, forge)) is None:
        return action is RepoAction.READ
    return action in repository.repo_actions and (not repository.closed or action not in _OPEN_ONLY)


def projects_allowing(action: RepoAction, *, forge: str, row: DeclaredRow | None = None) -> frozenset[str]:
    declared = declared_row() if row is None else row
    return frozenset(
        repo.canonical_path
        for repo in declared.repositories
        if repo.forge == forge and allows(repo.canonical_path, action, forge=forge, row=declared)
    )


def readable_declared_row(*, require_store: bool = False, live: bool = False) -> DeclaredRow:
    """The parsed row for a reader that has no protective answer of its own: an unread store refuses, never empties."""
    row = declared_row(require_store=require_store, live=live)
    if not row.readable:
        msg = f"the {REPOS_SETTING} row could not be read from the control database"
        raise DeclaredReposUnreadableError(msg)
    return row


def _actions(entry: Mapping[str, object], where: str) -> frozenset[RepoAction]:
    values = entry.get("actions")
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        msg = f"{where}: actions must be a list of action names"
        raise DeclaredReposError(msg)
    actions: set[RepoAction] = set()
    for value in values:
        try:
            actions.add(RepoAction(value))
        except ValueError as exc:
            msg = f"{where}: unknown action {value!r} in actions"
            raise DeclaredReposError(msg) from exc
    return frozenset(actions)


def _repository(name: str, entry: object, channels: Mapping[str, str]) -> RepoRow:
    where = f"repos row, repository {name!r}"
    if not isinstance(entry, dict):
        msg = f"{where}: must be a table"
        raise DeclaredReposError(msg)
    if unknown := sorted(set(entry) - _REPO_KEYS):
        msg = f"{where}: unknown key(s) {', '.join(unknown)}"
        raise DeclaredReposError(msg)
    project_path = text(entry, "project_path", where)
    if not canonical_forge_repository(project_path):
        msg = f"{where}: project_path {project_path!r} is not a namespace/project path"
        raise DeclaredReposError(msg)
    review = text(entry, "review", where)
    if review != REVIEWED_BY_THE_FACTORY and review not in channels:
        msg = f"{where}: review {review!r} is neither {REVIEWED_BY_THE_FACTORY!r} nor a declared review channel"
        raise DeclaredReposError(msg)
    forge = entry.get("forge", "gitlab")
    if not isinstance(forge, str) or forge not in FORGES:
        msg = f"{where}: forge must be one of {', '.join(sorted(FORGES))}"
        raise DeclaredReposError(msg)
    actions = _actions(entry, where)
    protected = frozenset(texts(entry, "protected_ci_files", where))
    if protected and RepoAction.CHANGE_CI in actions:
        msg = f"{where}: protected_ci_files requires change_ci to be absent"
        raise DeclaredReposError(msg)
    closed = flag(entry, "closed", where)
    exempt = issue_numbers(entry, where)
    if exempt and not closed:
        msg = f"{where}: closed_exempt_issues applies to a closed repository only"
        raise DeclaredReposError(msg)
    return RepoRow(
        name=name,
        project_path=project_path,
        default_branch=text(entry, "default_branch", where),
        review_team=choice(text(entry, "owner", where), OWNERS, "owner", where),
        review=review,
        enforces_mr_metadata=flag(entry, "enforces_mr_metadata", where),
        ci_test_jobs=texts(entry, "ci_test_jobs", where),
        repo_actions=actions,
        forge=forge,
        product_workflow=flag(entry, "product_workflow", where),
        protected_ci_files=protected,
        owner_merge=flag(entry, "owner_merge", where),
        merge_train=flag(entry, "merge_train", where),
        mandatory_e2e=flag(entry, "mandatory_e2e", where),
        merge_rules=rule_tables(entry, where),
        closed=closed,
        closed_exempt_issues=exempt,
        ci_dump_glob=checkout_glob(entry, "ci_dump_glob", where),
        test_database_env=url_variable(entry, "test_database_env", where),
        database=database(entry, where),
    )


def _tracker(name: str, entry: object) -> TrackerRow:
    where = f"repos row, tracker {name!r}"
    if not isinstance(entry, dict):
        msg = f"{where}: must be a table"
        raise DeclaredReposError(msg)
    if unknown := sorted(set(entry) - {"project_path", "routes"}):
        msg = f"{where}: unknown key(s) {', '.join(unknown)}"
        raise DeclaredReposError(msg)
    routes = string_map(entry, "routes", where)
    return TrackerRow(name=name, project_path=text(entry, "project_path", where), routes=tuple(routes.items()))


def _table(row: Mapping[str, object], key: str) -> dict[str, object]:
    value = row.get(key, {})
    if not isinstance(value, dict):
        msg = f"repos row: {key} must be a table"
        raise DeclaredReposError(msg)
    return value


def _named(instance: Mapping[str, object], key: str, known: Collection[str], what: str) -> str:
    value = instance.get(key, "")
    if not isinstance(value, str) or (value and value not in known):
        msg = f"repos row: instance {key} {value!r} names no declared {what}"
        raise DeclaredReposError(msg)
    return value


def _branch_prefix(instance: Mapping[str, object]) -> str:
    value = instance.get("branch_prefix", "")
    if not isinstance(value, str) or (value and not _BRANCH_PREFIX.fullmatch(value)):
        msg = f"repos row: instance branch_prefix {value!r} is not one branch name component and its slash"
        raise DeclaredReposError(msg)
    return value


def parse_row(value: object | None) -> DeclaredRow:
    """The declared table *value* holds; no row is an empty table, an invalid entry an error naming it.

    Every top-level value is a table keyed by name, as the registry rows are exported and imported: ``repositories``
    and ``trackers`` by name, ``review_channels`` and ``variant_aliases`` by name, and ``instance`` holding
    ``factory_repo``, ``engineering_review_channel`` and ``branch_prefix``. Repositories and trackers are served
    sorted by name.
    """
    if value is None:
        return DeclaredRow()
    if not isinstance(value, dict):
        msg = "repos row: must be a table"
        raise DeclaredReposError(msg)
    if unknown := sorted(set(value) - _ROW_KEYS):
        msg = f"repos row: unknown key(s) {', '.join(unknown)}"
        raise DeclaredReposError(msg)
    channels = string_map(value, "review_channels", "repos row")
    declared = _table(value, "repositories")
    repositories = tuple(_repository(name, declared[name], channels) for name in sorted(declared))
    names: dict[tuple[str, str], str] = {}
    for repo in repositories:
        identity = (repo.forge, repo.canonical_path)
        if identity in names:
            msg = (
                f"repos row: repositories {names[identity]!r} and {repo.name!r} both name "
                f"{repo.forge}:{repo.canonical_path}"
            )
            raise DeclaredReposError(msg)
        names[identity] = repo.name
    instance = _table(value, "instance")
    if unknown := sorted(set(instance) - INSTANCE_KEYS):
        msg = f"repos row: instance has unknown key(s) {', '.join(unknown)}"
        raise DeclaredReposError(msg)
    trackers = _table(value, "trackers")
    return DeclaredRow(
        repositories=repositories,
        trackers=tuple(_tracker(name, trackers[name]) for name in sorted(trackers)),
        factory_repo=_named(instance, "factory_repo", declared, "repository"),
        review_channels=channels,
        engineering_review_channel=_named(instance, "engineering_review_channel", channels, "review channel"),
        variant_aliases=string_map(value, "variant_aliases", "repos row"),
        branch_prefix=_branch_prefix(instance),
    )


if __name__ == "__main__":
    raise SystemExit(main())
