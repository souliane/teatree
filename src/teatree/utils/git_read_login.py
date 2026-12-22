"""The login of a git read, from the process that knows it already.

git asks its credential helper in a program of its own, which starts the whole application for one answer. A process
that has the application loaded puts the login into git's environment instead, where the first helper in the
configuration finds it. The application registers how a login is found; without it git asks its helper as before.
"""

import logging
from collections.abc import Callable, Mapping

logger = logging.getLogger(__name__)

type ReadLogin = Callable[[str], Mapping[str, str]]

_registered: list[ReadLogin] = []


def register_read_login(login: ReadLogin) -> None:
    _registered[:] = [login]


def read_login_env(url: str) -> dict[str, str]:
    """The variables that log a git read of *url* in; none when nothing is registered or no login is found."""
    try:
        return dict(_registered[0](url)) if _registered else {}
    except Exception:
        logger.warning("no login of this process for a git read; git asks its credential helper", exc_info=True)
        return {}
