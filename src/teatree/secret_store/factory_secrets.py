"""A deployed venue's Secret Manager settings and errors; ``teatree.utils.mounted_secrets`` reads its mounted files.

The Google Secret Manager project is optional: unset, nothing reads Google. No message built here carries a value.
"""

import os

from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING
from teatree.utils.secrets import SecretStoreError

METADATA_GUARD_SETTING = "FACTORY_METADATA_GUARD"
GCP_PROJECT_SETTING = "FACTORY_SECRET_PROJECT"
REPLICA_LOCATION_SETTING = "FACTORY_SECRET_REPLICA_LOCATION"
# where the rows the factory database still holds were sealed; only the copy into the user secrets opens it


def secret_project() -> str:
    return os.environ.get(GCP_PROJECT_SETTING, "").strip()


def replica_location() -> str:
    return os.environ.get(REPLICA_LOCATION_SETTING, "").strip()


def latest_version_command(secret: str, project: str) -> tuple[str, ...]:
    return ("gcloud", "secrets", "versions", "access", "latest", f"--secret={secret}", f"--project={project}")


def first_line(value: str) -> str:
    lines = value.strip().splitlines()
    return lines[0] if lines else ""


class FactoryStoreError(SecretStoreError):
    @classmethod
    def no_mount(cls) -> "FactoryStoreError":
        return NoMountError(f"this venue mounts no Secret Manager files: {MOUNT_DIR_SETTING} names their directory")

    @classmethod
    def write_refused(cls, name: str, container: str | None) -> "FactoryStoreError":
        where = f"Secret Manager secret {container!r}" if container else "no Secret Manager secret"
        return cls(
            f"factory secret {name!r} is read from {where}: the factory writes no secret, so change it in Secret "
            f"Manager (a person's own secret on the dashboard's secrets page)"
        )


class NoMountError(FactoryStoreError):
    pass
