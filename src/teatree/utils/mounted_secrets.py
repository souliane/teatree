"""Where a deployed venue mounts its secrets: one file per secret id in the directory ``FACTORY_SECRET_DIR`` names.

Each file is read at each use. Imports nothing from teatree, so the control database URL is read through it before
any settings load. Nothing here logs or repeats a value.
"""

import os
from collections.abc import Mapping
from pathlib import Path

MOUNT_DIR_SETTING = "FACTORY_SECRET_DIR"
#: The directory the deployed configuration names; a run pod's environment names none, so its self-check looks here.
DEFAULT_MOUNT_DIR = Path("/run/factory-secrets")
SKILL_SOURCE_KEY_ID = "factory-skill-source-key"
SKILL_SOURCE_KNOWN_HOSTS_ID = "factory-skill-source-known-hosts"


#: The secret id a mounting venue holds each kind of the instance's model credential under.
MODEL_CREDENTIAL_IDS = {"oauth": "factory-model-login", "api_key": "factory-model-api-key"}


def mount_directory(env: Mapping[str, str] = os.environ) -> Path | None:
    directory = env.get(MOUNT_DIR_SETTING, "").strip()
    return Path(directory) if directory else None


def mounted_payload(secret: str, env: Mapping[str, str] = os.environ) -> str | None:
    """The payload the venue mounts for secret id *secret*, or ``None`` when it mounts none."""
    directory = mount_directory(env)
    if directory is None:
        return None
    try:
        return (directory / secret).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
