"""Which role of the deployment this process is: the compose service sets it, a host process has none."""

import os

from teatree.deploy_roles import ROLE_SETTING, Role


def on_forge_writer() -> bool:
    return os.environ.get(ROLE_SETTING) == Role.FORGE_WRITER
