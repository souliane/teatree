"""Keep review and critic verification away from the live config database."""

import os
from collections.abc import Mapping

from teatree.config.control_database import control_db_url, names_database
from teatree.config.phase_names import REVIEW_PHASES, normalize_phase

CONFIG_WRITE_PHASE_ENV = "T3_CONFIG_WRITE_PHASE"
LIVE_DATABASE_REFUSAL = (
    "a review or critic session may not write the live control database; use a throwaway test database"
)


def _review_phase(phase: str) -> bool:
    normalized = normalize_phase(phase.replace("-", "_"))
    return normalized in REVIEW_PHASES or (
        normalized != "requesting_review" and normalized.endswith(("_review", "_reviewing"))
    )


def review_write_refusal_for_connection(
    settings_dict: Mapping[str, object], *, env: Mapping[str, str] = os.environ
) -> str | None:
    """Refuse a review or critic session's write through a connection to the database the control URL names."""
    if not _review_phase(env.get(CONFIG_WRITE_PHASE_ENV, "")):
        return None
    return LIVE_DATABASE_REFUSAL if names_database(settings_dict, control_db_url(env)) else None
