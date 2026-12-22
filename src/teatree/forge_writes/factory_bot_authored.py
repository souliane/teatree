"""Which remotes the factory bot authors: the factory's own two repos on the forge it is configured for."""

from teatree.config.repos_row import RemoteRepository, RepoAction, allows
from teatree.utils.git_remote import host_from_remote


def on_forge(remote: str, forge_url: str) -> bool:
    forge_host = host_from_remote(forge_url)
    return bool(forge_host) and host_from_remote(remote) == forge_host


def bot_authors(remote: str, forge_url: str) -> bool:
    target = RemoteRepository.from_url(remote)
    return (
        target is not None
        and on_forge(remote, forge_url)
        and allows(target.project, RepoAction.WRITE_AS_BOT, forge=target.forge)
    )
