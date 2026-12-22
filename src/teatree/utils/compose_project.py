"""The compose project of the deployed stack, resolved with the host launcher's precedence."""

import os

from teatree.utils import host_os

DEFAULT_COMPOSE_PROJECT = "teatree"


def production_compose_project() -> str:
    """The project the host launcher dispatches into; inside a container, always the default.

    the host launcher forwards no project variable into the container, so one set there is a
    worktree stack's ``COMPOSE_PROJECT_NAME``, never the deployed stack's.
    """
    if host_os.running_in_a_container():
        return DEFAULT_COMPOSE_PROJECT
    return (
        os.environ.get("FACTORY_COMPOSE_PROJECT") or os.environ.get("COMPOSE_PROJECT_NAME") or DEFAULT_COMPOSE_PROJECT
    )
