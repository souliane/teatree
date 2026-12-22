"""Tuning values the factory ran on their shipped default because their store could not be read, for the doctor."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from teatree import paths

logger = logging.getLogger(__name__)

_FILE_NAME = "degraded-tuning.json"


def _marker_path() -> Path:
    return paths.DATA_DIR / _FILE_NAME


def degraded_tuning_values() -> dict[str, dict[str, str]]:
    """Each degraded key with when it started and why; empty when every tuning value reads from its store."""
    try:
        data = json.loads(_marker_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if isinstance(key, str) and isinstance(value, dict)}


def record_degraded(key: str, reason: str) -> None:
    current = degraded_tuning_values()
    since = current.get(key, {}).get("since") or datetime.now(UTC).isoformat(timespec="seconds")
    current[key] = {"since": since, "reason": reason}
    _write(current)


def clear_degraded(key: str) -> None:
    current = degraded_tuning_values()
    if current.pop(key, None) is not None:
        _write(current)


def _write(data: dict[str, dict[str, str]]) -> None:
    path = _marker_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = path.with_suffix(".tmp")
        staging.write_text(json.dumps(data), encoding="utf-8")
        staging.replace(path)
    except OSError:
        logger.warning("could not record the degraded tuning values at %s", path, exc_info=True)
