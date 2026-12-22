"""Which GitLab writes go to the forge writer: a project the worker holds no write credential for."""

from teatree.forge_identity.deployed_role import on_forge_writer
from teatree.forge_writer.policy import PolicyRefusalError, admit
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.forge_writes.factory_bot_authored import bot_authors
from teatree.utils.forge import GITLAB_API_URL
from teatree.utils.git_remote import gitlab_remote


def writer_relay_for(base_url: str, project: str) -> ForgeWriterRelay | None:
    relay = ForgeWriterRelay.for_venue()
    if not project or relay is None or on_forge_writer() or base_url != GITLAB_API_URL:
        return None
    return None if bot_authors(gitlab_remote(project), base_url) else relay


def writer_policy_refusal(method: str, endpoint: str) -> str:
    try:
        admit(method, endpoint)
    except PolicyRefusalError as exc:
        return str(exc)
    return ""
