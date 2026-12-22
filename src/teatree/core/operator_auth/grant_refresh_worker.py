import logging
from threading import Event, Thread

from django.db import DatabaseError, close_old_connections

from teatree.core.operator_auth.operator_oauth import refresh_due_approval_grants

logger = logging.getLogger(__name__)
_POLL_SECONDS = 15


def _serve() -> None:
    pause = Event()
    while True:
        try:
            refresh_due_approval_grants()
        except DatabaseError as error:
            logger.warning("approval grant renewal could not reach the database (%s)", type(error).__name__)
        finally:
            close_old_connections()
        pause.wait(_POLL_SECONDS)


def start() -> None:
    Thread(target=_serve, name="approval-grant-renewal", daemon=True).start()
