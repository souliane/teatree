from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from django.db import OperationalError

from teatree.core.management.commands import _pr_control_db

CONNECTION_REFUSED = 'connection to server at "db" (10.0.0.5), port 5432 failed: Connection refused'


@contextmanager
def control_db_down() -> Iterator[None]:
    """The control database refuses every connection the ``pr`` command opens."""
    down = MagicMock()
    down.ensure_connection.side_effect = OperationalError(CONNECTION_REFUSED)
    with patch.object(_pr_control_db, "connection", down):
        yield
