"""The e2e suite the built-in overlay answers for: the instance's one declared e2e repository."""

from teatree.config.loader import load_e2e_repos
from teatree.seam_default.repos import declared_repos


def declared_e2e_config() -> dict[str, str]:
    """The runner of the one ``e2e_repos`` entry, its project path from the repository table.

    None or several entries declare no suite of the overlay's own: a run then names its repository with ``--repo``.
    """
    repos = load_e2e_repos()
    if len(repos) != 1:
        return {}
    (repo,) = repos
    config = {"runner": repo.runner or "external", "url": repo.url, "ref": repo.branch, "e2e_dir": repo.e2e_dir}
    if repo.runner == "project":
        config |= {"test_dir": repo.e2e_dir, "pytest_args": repo.pytest_args}
        config |= {"settings_module": repo.settings_module} if repo.settings_module else {}
    if project_path := declared_repos().project_path_by_name.get(repo.name, ""):
        config["project_path"] = project_path
    return config
