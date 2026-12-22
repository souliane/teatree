from collections.abc import Iterable, Mapping

from teatree.config.repos_row import DeclaredRow, RemoteRepository, RepoAction, declared_row
from teatree.utils.git_remote import remote_coordinates
from teatree.utils.gitlab_project_path import canonical_project_path

UNPARSEABLE_REMOTE = "a remote URL the writer rules cannot parse"


def ruled_ci_files() -> Mapping[str, frozenset[str]]:
    """The colleagues' repositories the instance declares, each with the CI files a push may not change."""
    return declared_row().protected_ci_by_project


def declares_no_ci_files(project: str) -> bool:
    """Whether the readable declarations protect CI files on *project* and name none of them."""
    files = ruled_ci_files().get(canonical_project_path(project))
    return files is not None and not files


def ruled_when_read(project: str, *, forge: str = "gitlab") -> bool | None:
    """Whether the repository uses the product workflow, or ``None`` while the declarations cannot be read."""
    return declared_row().colleague_repository_when_read(project, forge)


def is_ruled_project(project: str, *, forge: str = "gitlab") -> bool:
    """Whether the repository uses the product workflow; every project does while the declarations cannot be read."""
    return DeclaredRow.colleagues_read(project, forge)


def governed_destination(repository: RemoteRepository) -> bool:
    return repository.uses_product_workflow() or (
        not repository.refusal(RepoAction.PUSH_BRANCH) and bool(repository.refusal(RepoAction.CHANGE_CI))
    )


def ruled_project_of_remote(url: str) -> str:
    if (repository := RemoteRepository.from_url(url)) is not None:
        return repository.project if governed_destination(repository) else ""
    return project_of_remote(url)


def project_of_remote(url: str) -> str:
    if (repository := RemoteRepository.from_url(url)) is not None:
        return repository.project
    return UNPARSEABLE_REMOTE if remote_coordinates(url.strip()) is None else ""


def ruled_address(urls: Iterable[str]) -> str:
    """``host/project`` of the one governed repository *urls* name, ``""`` when they name none or more than one."""
    addresses = {
        f"{located[0].rstrip('.').casefold()}/{repository.project}"
        for url in urls
        if (repository := RemoteRepository.from_url(url)) is not None
        and governed_destination(repository)
        and (located := remote_coordinates(url.strip())) is not None
    }
    return next(iter(addresses)) if len(addresses) == 1 else ""
