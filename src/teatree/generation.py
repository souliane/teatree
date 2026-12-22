"""Which immutable code generation this process runs — read from the image, never configured.

An image bakes ``FACTORY_GENERATION=<commit sha>``;
a process started from a source checkout (a dev stack, a laptop, CI) has none and is the
legacy generation ``""``, which keeps every pre-generation behaviour.
"""

import os

GENERATION_ENV = "FACTORY_GENERATION"
CLONE_DIR_ENV = "FACTORY_CLONE_DIR"
IMAGE_REPOSITORY = "teatree-factory"
WORKER_GENERATION_TABLE = "teatree_worker_generation"

_SHORT_SHA_LENGTH = 12

#: What a child process needs to prove the same primary source root, and so open the same data dir.
PRIMARY_PROOF_VARIABLES = frozenset({CLONE_DIR_ENV, GENERATION_ENV})

#: The one fix for a missing or drifted dependency: the image is rebuilt, never repaired in place.
IMAGE_ENV_REMEDY = "roll out a freshly built factory image (its `uv sync` installs every declared dependency)"


def current_generation() -> str:
    return os.environ.get(GENERATION_ENV, "").strip()


def is_image_generation() -> bool:
    return bool(current_generation())


def short_sha(sha: str) -> str:
    return f"{sha:.{_SHORT_SHA_LENGTH}}"


def generation_image(sha: str) -> str:
    repository = os.environ.get("FACTORY_IMAGE_REPOSITORY", "").strip() or IMAGE_REPOSITORY
    return f"{repository}:{sha}"
