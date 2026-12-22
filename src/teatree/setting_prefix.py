"""Settings and secrets carry the ``FACTORY_`` prefix; a name still on the retired ``TEATREE_`` one stops a start.

A leaf: the start check of every role (:mod:`teatree.deploy_roles`) and ``t3 doctor`` refuse while one is set and
name its new name, so a value set outside the repository is never dropped without a word.
"""

import os
from collections.abc import Mapping

PREFIX = "FACTORY_"
RETIRED_PREFIX = "TEATREE_"


def retired_names_refusal(env: Mapping[str, str] | None = None) -> str:
    """Why this environment cannot start: each name it sets on the retired prefix, with its new name; else ``""``."""
    environment = os.environ if env is None else env
    retired = sorted(name for name in environment if name.startswith(RETIRED_PREFIX))
    if not retired:
        return ""
    renamed = ", ".join(f"{name} is now {PREFIX}{name.removeprefix(RETIRED_PREFIX)}" for name in retired)
    return f"settings carry the {PREFIX} prefix: {renamed}; rename them and restart"
