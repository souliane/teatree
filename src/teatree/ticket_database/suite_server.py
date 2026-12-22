"""The test server of a repository whose suite makes its own test databases, named by the variable the suite reads.

A repository declares that variable (``test_database_env`` in the ``repos`` row); the worker writes it into the run's
snapshot. The run pod's runner gives it to everything the run starts, so ``t3 run tests``, an e2e suite and a plain
``pytest`` reach the same server.
"""

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from teatree.utils.run_database import RunDatabase, RunDatabaseUnavailableError

#: The key of a worktree's ``extra`` in a run's snapshot holding the ``test_database_env`` its repository declares.
TEST_DATABASE_ENV_KEY: Final = "test_database_env"


def declared_variables(snapshot: Path) -> frozenset[str]:
    entries = json.loads(snapshot.read_text(encoding="utf-8"))
    extras = (entry["fields"]["extra"] for entry in entries if entry["model"].endswith(".worktree"))
    return frozenset(name for extra in extras if (name := extra.get(TEST_DATABASE_ENV_KEY)))


def suite_server_env(snapshot: str, pod: Mapping[str, str]) -> dict[str, str]:
    """Each declared variable with the address of the run pod's own server; none on a shared server or without one."""
    if not snapshot:
        return {}
    try:
        variables = declared_variables(Path(snapshot))
        server = RunDatabase.from_env(pod) if variables else None
        return {} if server is None or server.shared else dict.fromkeys(variables, server.url(server.user))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RunDatabaseUnavailableError) as exc:
        sys.stderr.write(f"the run's tests get no database server: {exc}\n")
        return {}
