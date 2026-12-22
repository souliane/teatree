"""What the worker reads from the forge as the factory bot: a project's CI path and a file on its default branch."""

from teatree.agent_sandbox.ci_config_path import forge_ci_path
from teatree.forge_identity.introspect import raw_file
from teatree.seam_default import overlay_settings
from teatree.seam_default.credentials import factory_bot_token


class BotTokenMissingError(ValueError):
    pass


def ci_config_path(project: str) -> str | None:
    bot_token = factory_bot_token()
    return forge_ci_path(overlay_settings.GITLAB_URL, lambda _project: bot_token)(project)


def default_branch_file(project: str, path: str) -> str:
    if not (bot_token := factory_bot_token()):
        raise BotTokenMissingError
    return raw_file(project, path, "HEAD", bot_token)
