"""The repository table in force: the instance's ``repos`` settings row, typed for its readers.

:mod:`teatree.config.repos_row` reads and checks the row; this module is the one entry point every reader takes,
:func:`declared_repos`, with each view derived here once. No row declares nothing, and every reader works on the empty
table: a lookup by name misses and answers its empty value.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NamedTuple

from teatree.config.repos_row import (
    REVIEWED_BY_THE_FACTORY,
    DeclaredRow,
    RepoAction,
    RepoRow,
    allows,
    readable_declared_row,
)
from teatree.core.review.mr_triage import RepoOwner
from teatree.core.review.review_route import ReviewChannel, ReviewedByFactory
from teatree.deployment_mode import holds
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.gitlab_project_path import canonical_project_path

logger = logging.getLogger(__name__)


class RepoSpec(NamedTuple):
    """One declared repository.

    ``default_branch`` is the branch treated as the repo's trunk; it must exist on the forge
    (:mod:`teatree.seam_default.declared_trunk` enforces it). ``project_path`` is the full project path, declared
    because it is not derivable from ``name``. ``owner`` is which team reviews the repo and ``review`` where
    its merge requests are asked for review. ``enforces_mr_metadata`` is whether the repo's own CI checks merge request
    titles and descriptions. ``ci_test_jobs`` names the merge request pipeline jobs (a name or a glob) whose results
    are the repo's test evidence; empty means the testing agent runs the tests.
    """

    name: str
    default_branch: str
    project_path: str
    owner: RepoOwner
    review: ReviewChannel | ReviewedByFactory
    enforces_mr_metadata: bool
    ci_test_jobs: tuple[str, ...] = ()


class TrackerSpec(NamedTuple):
    name: str
    project_path: str
    routes: tuple[tuple[str, str], ...]


REVIEWED_BY_FACTORY = ReviewedByFactory.THE_FACTORY
_NO_CHANNEL = ReviewChannel("", "")


@dataclass(frozen=True, slots=True)
class DeclaredRepos:
    """The repository table in force, with every view the readers need, derived from it on each read."""

    row: DeclaredRow

    def _review(self, repo: RepoRow) -> ReviewChannel | ReviewedByFactory:
        if repo.review == REVIEWED_BY_THE_FACTORY:
            return REVIEWED_BY_FACTORY
        return ReviewChannel(repo.review, self.row.review_channels[repo.review])

    @property
    def specs(self) -> tuple[RepoSpec, ...]:
        return tuple(
            RepoSpec(
                name=repo.name,
                default_branch=repo.default_branch,
                project_path=repo.project_path,
                owner=RepoOwner(repo.review_team),
                review=self._review(repo),
                enforces_mr_metadata=repo.enforces_mr_metadata,
                ci_test_jobs=repo.ci_test_jobs,
            )
            for repo in self.row.repositories
        )

    @property
    def trackers(self) -> tuple[TrackerSpec, ...]:
        return tuple(TrackerSpec(tracker.name, tracker.project_path, tracker.routes) for tracker in self.row.trackers)

    @property
    def factory_repo(self) -> str:
        return self.row.factory_repo

    @property
    def review_channel(self) -> ReviewChannel:
        name = self.row.engineering_review_channel
        return ReviewChannel(name, self.row.review_channels[name]) if name else _NO_CHANNEL

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(repo.name for repo in self.row.repositories)

    @property
    def default_branches(self) -> dict[str, str]:
        return {repo.name: repo.default_branch for repo in self.row.repositories}

    @property
    def project_paths(self) -> tuple[str, ...]:
        return tuple(repo.project_path for repo in self.row.repositories)

    @property
    def project_path_by_name(self) -> dict[str, str]:
        return {repo.name: repo.project_path for repo in self.row.repositories}

    @property
    def factory_project(self) -> str:
        """The factory's own project path; empty while no row declares the factory's repository."""
        factory = self.row.factory_repo_row
        return factory.project_path if factory is not None else ""

    @property
    def followup_project_paths(self) -> tuple[str, ...]:
        """The repos the follow-up loops sweep for merge requests."""
        return tuple(
            repo.project_path
            for repo in self.row.repositories
            if repo.name != self.factory_repo
            and allows(repo.canonical_path, RepoAction.REVIEW, forge=repo.forge, row=self.row)
        )

    @property
    def ci_dump_globs(self) -> dict[str, str]:
        """Each repository that commits a migrated test database, by project path, with its glob under the checkout."""
        return {repo.project_path: repo.ci_dump_glob for repo in self.row.repositories if repo.ci_dump_glob}

    @property
    def test_database_envs(self) -> dict[str, str]:
        """Each repository whose suite makes its own test databases, by project path, with its server's variable."""
        return {repo.project_path: repo.test_database_env for repo in self.row.repositories if repo.test_database_env}

    @property
    def tracker_by_name(self) -> dict[str, TrackerSpec]:
        return {tracker.name: tracker for tracker in self.trackers}

    @property
    def issue_project_paths(self) -> tuple[str, ...]:
        """Every project whose issues the factory can file into, read or route: each repo and each issue tracker."""
        return tuple(dict.fromkeys((*self.project_paths, *(tracker.project_path for tracker in self.row.trackers))))

    @property
    def review_request_channels(self) -> tuple[ReviewChannel, ...]:
        """Every channel the table posts review requests in, once each, in declaration order."""
        return tuple(dict.fromkeys(spec.review for spec in self.specs if isinstance(spec.review, ReviewChannel)))

    @property
    def review_by_project_path(self) -> dict[str, ReviewChannel | ReviewedByFactory]:
        return {canonical_project_path(spec.project_path): spec.review for spec in self.specs}

    @property
    def owner_by_repo_ref(self) -> dict[str, RepoOwner]:
        return {ref: spec.owner for spec in self.specs for ref in (spec.name, spec.project_path)}

    @property
    def mandatory_e2e_project_paths(self) -> tuple[str, ...]:
        """The repos the mandatory end-to-end gate applies to; every other repo, known or not, is exempt."""
        return tuple(repo.project_path for repo in self.row.repositories if repo.mandatory_e2e)

    @property
    def owner_merge_project_paths(self) -> tuple[str, ...]:
        """The repositories the owner-merge loop merges an owner's merge request in."""
        return tuple(
            repo.project_path
            for repo in self.row.repositories
            if repo.owner_merge and allows(repo.canonical_path, RepoAction.MERGE, forge=repo.forge, row=self.row)
        )

    @property
    def merge_train_project_paths(self) -> tuple[str, ...]:
        """Repositories left out of the owner-merge loop for their merge train.

        The bot's merge requests there are still listed, so each is refused in words rather than skipped.
        """
        return tuple(repo.project_path for repo in self.row.repositories if repo.merge_train)

    def merge_rules_for(self, project_path: str) -> tuple[Mapping[str, object], ...] | None:
        """The merge rules *project_path* declares; ``None`` when it declares none, so the default rules apply."""
        wanted = canonical_project_path(project_path)
        return next(
            (repo.merge_rules for repo in self.row.repositories if canonical_project_path(repo.project_path) == wanted),
            None,
        )

    @property
    def closed_projects(self) -> Mapping[str, tuple[int, ...]]:
        """The projects closed to the factory's writes, each with the issues still open to it."""
        return self.row.closed_projects


def declared_repos() -> DeclaredRepos:
    """The one reader of the declared repository data, read on every call so no module keeps an import-time copy.

    A store that could not be read raises :class:`~teatree.config.repos_row.DeclaredReposUnreadableError`.
    """
    return DeclaredRepos(row=readable_declared_row())


def repo_review_for_slug(slug: str) -> ReviewChannel | ReviewedByFactory | None:
    """The review route the table declares for the project *slug*; ``None`` for a project with no row.

    Keyed on the canonical full project path, so a same-named repo in another namespace and a bare name
    both stay undeclared rather than inheriting a row's route. On a personal instance a colleague approves every
    change, so a repository the factory reviews itself is asked for review in the engineering channel instead.
    """
    table = declared_repos()
    route = table.review_by_project_path.get(canonical_project_path(slug))
    return table.review_channel if route is REVIEWED_BY_FACTORY and holds("colleague_approval") else route


def repo_owner_for_slug(slug: str) -> RepoOwner:
    """Which team reviews *slug* — a bare repo name or a full project path.

    An undeclared path has no review team. The project path must match in full.
    """
    return declared_repos().owner_by_repo_ref.get(canonical_project_path(slug) or slug.strip("/"), RepoOwner.UNLISTED)


def clone_url(project_path: str, *, forge: str, gitlab_api: str) -> str:
    """The https clone URL for *project_path* on *forge*, carrying no credential; any forge but GitHub is the GitLab."""
    if forge == "github":
        return f"https://{FORGE_HOSTS['github']}/{project_path}.git"
    return gitlab_clone_url(gitlab_api, project_path)


def gitlab_clone_url(api_url: str, project_path: str) -> str:
    """The https clone URL for *project_path* on the instance *api_url* addresses, carrying no credential."""
    base = api_url.rstrip("/").removesuffix("/api/v4").rstrip("/")
    return f"{base}/{project_path}.git"
