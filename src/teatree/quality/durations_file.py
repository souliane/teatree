"""Read the recorded test durations used by CI, the local test selector and the doctor."""

import json
import sys
from pathlib import Path

DURATIONS_PATH = Path("dev") / "test_durations.json"


class DurationsUnreadableError(RuntimeError):
    """A corrupt measurement must stop its consumer: an empty mapping would hide the read failure."""


def read_durations(path: Path) -> dict[str, float]:
    """Return seconds by test ID or file, or an empty mapping for a missing file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:  # Both malformed JSON and undecodable UTF-8 raise ValueError.
        message = f"{path} could not be read as durations JSON: {exc}"
        raise DurationsUnreadableError(message) from exc
    if not isinstance(data, dict):
        message = f"{path} is not a durations mapping (got {type(data).__name__})"
        raise DurationsUnreadableError(message)
    for node_id, seconds in data.items():
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds <= sys.float_info.max:
            message = f"invalid recorded duration for {node_id!r} in {path}: expected a finite nonnegative number"
            raise DurationsUnreadableError(message)
        data[node_id] = float(seconds)
    return data


def recorded_durations() -> dict[str, float]:
    """The durations recorded for the checkout the process runs in."""
    return read_durations(DURATIONS_PATH)
