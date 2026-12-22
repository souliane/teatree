"""The instance's e2e suites as the worker writes them into a run's snapshot: a run pod reads no database."""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final

RUN_CONTEXT_SETTING: Final = "FACTORY_AGENT_RUN_CONTEXT"
#: The key of the ticket's ``extra`` in the snapshot.
E2E_REPOS_KEY: Final = "e2e_repos"


def e2e_repos_of_the_run(env: Mapping[str, str] = os.environ) -> Mapping[str, Mapping[str, object]]:
    """The suites the snapshot of the run this process belongs to declares; none outside a run."""
    if not (snapshot := env.get(RUN_CONTEXT_SETTING)):
        return {}
    entries = json.loads(Path(snapshot).read_text(encoding="utf-8"))
    ticket = next(entry for entry in entries if entry["model"].endswith(".ticket"))
    return ticket["fields"]["extra"].get(E2E_REPOS_KEY, {})
