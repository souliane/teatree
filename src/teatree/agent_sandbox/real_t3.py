"""The image's own ``t3``, which a run pod starts for a command it runs itself: a slot's ``t3`` and a job's steps."""

from collections.abc import Mapping
from typing import Final

REAL_T3_SETTING: Final = "FACTORY_AGENT_REAL_T3"
DEFAULT_REAL_T3: Final = "/opt/factory/venv/bin/t3"


def real_t3(env: Mapping[str, str]) -> str:
    return env.get(REAL_T3_SETTING, DEFAULT_REAL_T3)
